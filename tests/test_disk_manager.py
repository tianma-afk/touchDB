"""Tests for Day 5 Part 2: page-based DiskManager."""

from pathlib import Path
import tempfile
import unittest

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.disk_manager import DiskManager
from touchdb.storage.row_codec import decode_row, encode_row
from touchdb.storage.slotted_page import PAGE_SIZE, SlottedPage


class TestDiskManager(unittest.TestCase):
    """验证页式磁盘管理器的创建、SlottedPage 持久化、空闲页恢复复用与异常拦截。"""

    def test_create_allocate_slotted_page_roundtrip_and_stats(self) -> None:
        schema = TableSchema(
            name="students",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("name", DataType.TEXT),
                Column("score", DataType.REAL),
                Column("active", DataType.BOOLEAN),
            ),
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "nested" / "tables" / "students.tdb"
            with DiskManager(db_path) as dm:
                self.assertTrue(db_path.exists())
                self.assertEqual(db_path.stat().st_size, 0)
                self.assertEqual(dm.page_count, 0)
                self.assertEqual(len(dm.free_pages), 0)
                self.assertEqual(dm.stats()["active_pages"], 0)

                p0 = dm.allocate_page()
                p1 = dm.allocate_page()
                p2 = dm.allocate_page()
                self.assertEqual((p0, p1, p2), (0, 1, 2))
                self.assertEqual(db_path.stat().st_size, 3 * PAGE_SIZE)

                page0 = SlottedPage.create(p0, next_page_id=p1)
                page0.insert_record(encode_row(schema, (1, "张三", 95.5, True)))
                page0.insert_record(encode_row(schema, (2, None, 88.0, False)))

                page1 = SlottedPage.create(p1, next_page_id=p2)
                page1.insert_record(encode_row(schema, (3, "李四", 76.25, True)))

                page2 = SlottedPage.create(p2)
                page2.insert_record(encode_row(schema, (4, "王五", 100.0, True)))

                # 同时验证 bytes 与 bytearray 写入
                dm.write_page(p0, page0.to_bytes())
                dm.write_page(p1, bytearray(page1.to_bytes()))
                dm.write_page(p2, page2.to_bytes())
                dm.sync()

                restored0 = SlottedPage.from_bytes(dm.read_page(p0))
                restored1 = SlottedPage.from_bytes(dm.read_page(p1))
                restored2 = SlottedPage.from_bytes(dm.read_page(p2))

                self.assertEqual(restored0.to_bytes(), page0.to_bytes())
                self.assertEqual(restored1.to_bytes(), page1.to_bytes())
                self.assertEqual(restored2.to_bytes(), page2.to_bytes())
                self.assertEqual(restored0.next_page_id, p1)
                self.assertEqual(
                    [decode_row(schema, record) for _, record in restored0.iter_records()],
                    [(1, "张三", 95.5, True), (2, None, 88.0, False)],
                )
                self.assertEqual(
                    [decode_row(schema, record) for _, record in restored1.iter_records()],
                    [(3, "李四", 76.25, True)],
                )

                self.assertEqual(dm.read_count, 3)
                self.assertEqual(dm.write_count, 3)
                self.assertEqual(dm.alloc_count, 3)
                self.assertEqual(dm.dealloc_count, 0)
                self.assertEqual(
                    dm.stats(),
                    {
                        "file_size_bytes": 3 * PAGE_SIZE,
                        "total_pages": 3,
                        "free_pages": 0,
                        "active_pages": 3,
                        "read_count": 3,
                        "write_count": 3,
                        "alloc_count": 3,
                        "dealloc_count": 0,
                    },
                )

    def test_deallocate_restart_recovery_and_smallest_free_page_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "items.tdb"
            dm = DiskManager(str(db_path))
            try:
                page_ids = [dm.allocate_page() for _ in range(4)]
                self.assertEqual(page_ids, [0, 1, 2, 3])

                for pid in page_ids:
                    sp = SlottedPage.create(pid)
                    sp.insert_record(f"row-{pid}".encode("utf-8"))
                    dm.write_page(pid, sp.to_bytes())

                # 先释放 2 再释放 1，验证释放后拦截读写与磁盘全零覆写
                dm.deallocate_page(2)
                dm.deallocate_page(1)
                self.assertEqual(dm.page_count, 4)
                self.assertEqual(len(dm.free_pages), 2)
                self.assertEqual(dm.stats()["active_pages"], 2)
                self.assertEqual(dm.dealloc_count, 2)

                with self.assertRaises(DatabaseError):
                    dm.read_page(1)
                with self.assertRaises(DatabaseError):
                    dm.read_page(2)
                with self.assertRaises(DatabaseError):
                    dm.write_page(1, SlottedPage.create(1).to_bytes())
                with self.assertRaises(DatabaseError):
                    dm.deallocate_page(1)
            finally:
                dm.close()

            raw_bytes = db_path.read_bytes()
            self.assertEqual(raw_bytes[PAGE_SIZE : 2 * PAGE_SIZE], b"\x00" * PAGE_SIZE)
            self.assertEqual(raw_bytes[2 * PAGE_SIZE : 3 * PAGE_SIZE], b"\x00" * PAGE_SIZE)

            # 重启 DiskManager：自动扫描并恢复空闲页 1 和 2
            with DiskManager(db_path) as reopened:
                self.assertEqual(reopened.page_count, 4)
                self.assertEqual(len(reopened.free_pages), 2)
                self.assertEqual(reopened.stats()["active_pages"], 2)
                self.assertEqual(reopened.free_pages, {1, 2})
                self.assertEqual(reopened.read_count, 0)

                # 活跃页 0、3 保持完整可读，已释放页仍不可读
                self.assertEqual(
                    SlottedPage.from_bytes(reopened.read_page(0)).get_record(0),
                    b"row-0",
                )
                self.assertEqual(
                    SlottedPage.from_bytes(reopened.read_page(3)).get_record(0),
                    b"row-3",
                )
                with self.assertRaises(DatabaseError):
                    reopened.read_page(1)

                # 优先弹出最小空闲页号（先 1 后 2），复用时不扩充文件；之后再分配才扩充页 4
                reused_first = reopened.allocate_page()
                reused_second = reopened.allocate_page()
                grown_page = reopened.allocate_page()
                self.assertEqual((reused_first, reused_second, grown_page), (1, 2, 4))
                self.assertEqual(reopened.page_count, 5)
                self.assertEqual(len(reopened.free_pages), 0)
                self.assertEqual(reopened.stats()["active_pages"], 5)

                reused_sp = SlottedPage.create(reused_first)
                reused_sp.insert_record(b"reused-1")
                reopened.write_page(reused_first, reused_sp.to_bytes())
                self.assertEqual(
                    SlottedPage.from_bytes(reopened.read_page(reused_first)).get_record(0),
                    b"reused-1",
                )

            # 再次重开验证：复用并写入有效 SlottedPage 的页 1 不再被视为空闲页，而未写入的页 2、4 仍恢复为空闲页
            with DiskManager(db_path) as third_open:
                self.assertEqual(third_open.free_pages, {2, 4})
                self.assertEqual(
                    SlottedPage.from_bytes(third_open.read_page(1)).get_record(0),
                    b"reused-1",
                )

    def test_zero_header_page_recovered_and_cleaned_on_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "partial_zero.tdb"
            # 构造第 0 页为前 16 字节全零但尾部有残留字节的失效页
            db_path.write_bytes(b"\x00" * 16 + b"\xff" * (PAGE_SIZE - 16))

            with DiskManager(db_path) as dm:
                self.assertEqual(dm.page_count, 1)
                self.assertEqual(dm.free_pages, {0})
                reused = dm.allocate_page()
                self.assertEqual(reused, 0)
                self.assertEqual(dm.read_page(0), b"\x00" * PAGE_SIZE)

    def test_error_handling_closed_state_and_windows_delete_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)

            # 1. 文件大小不是 PAGE_SIZE 整数倍时拒绝打开且不泄漏文件句柄
            bad_file = tmp_root / "corrupted.tdb"
            bad_file.write_bytes(b"\x01" * (PAGE_SIZE + 17))
            with self.assertRaises(DatabaseError):
                DiskManager(bad_file)
            bad_file.unlink()

            # 2. 路径指向目录时报错
            with self.assertRaises(DatabaseError):
                DiskManager(tmp_root)

            # 3. 越界读写、非法页数据长度、关闭后读写以及 Windows 删除文件
            db_path = tmp_root / "errors.tdb"
            dm = DiskManager(db_path)
            pid = dm.allocate_page()
            self.assertEqual(pid, 0)

            for bad_id in (-1, 1, True, "0"):
                with self.subTest(bad_id=bad_id):
                    with self.assertRaises(DatabaseError):
                        dm.read_page(bad_id)  # type: ignore[arg-type]
                    with self.assertRaises(DatabaseError):
                        dm.write_page(bad_id, b"\x01" * PAGE_SIZE)  # type: ignore[arg-type]
                    with self.assertRaises(DatabaseError):
                        dm.deallocate_page(bad_id)  # type: ignore[arg-type]

            with self.assertRaises(DatabaseError):
                dm.write_page(0, b"\x01" * (PAGE_SIZE - 1))
            with self.assertRaises(DatabaseError):
                dm.write_page(0, b"\x01" * (PAGE_SIZE + 1))
            with self.assertRaises(DatabaseError):
                dm.write_page(0, "not-bytes")  # type: ignore[arg-type]

            dm.close()
            # close() 幂等
            dm.close()

            with self.assertRaises(DatabaseError):
                dm.read_page(0)
            with self.assertRaises(DatabaseError):
                dm.write_page(0, b"\x01" * PAGE_SIZE)
            with self.assertRaises(DatabaseError):
                dm.allocate_page()
            with self.assertRaises(DatabaseError):
                dm.deallocate_page(0)
            with self.assertRaises(DatabaseError):
                dm.sync()

            # 在打开状态下调用 delete_file() 也能在 Windows 下顺利关闭句柄并删除文件
            dm2 = DiskManager(db_path)
            dm2.delete_file()
            self.assertFalse(db_path.exists())
            self.assertEqual(dm2.stats()["file_size_bytes"], 0)
            # 再次调用 delete_file() 保持幂等
            dm2.delete_file()
