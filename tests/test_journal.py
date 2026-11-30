"""回滚日志 UndoJournal 与 DiskManager 写前日志挂钩的测试。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from touchdb.errors import DatabaseError
from touchdb.storage.disk_manager import DiskManager
from touchdb.storage.journal import UndoJournal, restore_from_journal
from touchdb.storage.slotted_page import PAGE_SIZE, SlottedPage

# 日志文件头：魔数 4 字节 + 版本号 4 字节
JOURNAL_HEADER_BYTES = 8


def make_page(page_id: int, text: str) -> bytes:
    """生成只含一条记录的合法槽页镜像。"""
    page = SlottedPage.create(page_id)
    page.insert_record(text.encode("utf-8"))
    return page.to_bytes()


def fill_pages(disk_manager: DiskManager, page_count: int, label: str) -> None:
    """依次分配 page_count 个页，页内记录为 "<label>-<页号>"。"""
    for _ in range(page_count):
        page_id = disk_manager.allocate_page()
        disk_manager.write_page(page_id, make_page(page_id, f"{label}-{page_id}"))


def write_data_file(path: Path, label: str, page_count: int = 3) -> None:
    """重新生成一个数据文件，不挂日志。"""
    path.unlink(missing_ok=True)
    with DiskManager(path) as disk_manager:
        fill_pages(disk_manager, page_count, label)


def page_text(disk_manager: DiskManager, page_id: int) -> str:
    """读出页内第 0 条记录的文本。"""
    record = SlottedPage.from_bytes(disk_manager.read_page(page_id)).get_record(0)
    return record.decode("utf-8")


def read_page_texts(path: Path) -> list[str]:
    """按页号顺序读出数据文件每页的第 0 条记录。"""
    with DiskManager(path) as disk_manager:
        return [page_text(disk_manager, page_id) for page_id in range(disk_manager.num_pages())]


class TestUndoJournal(unittest.TestCase):
    """验证日志文件的生命周期、记录去重、落盘次数以及按日志还原数据文件。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.data_dir = Path(temp_dir.name)
        self.data_path = self.data_dir / "items.tdb"
        self.journal = UndoJournal(self.data_dir)
        self.addCleanup(self.journal.close)

    def test_lifecycle_and_argument_checks(self) -> None:
        self.assertFalse(self.journal.is_active)
        inactive_calls = (
            lambda: self.journal.record_file_size("items.tdb", 1),
            lambda: self.journal.record_page("items.tdb", 0, bytes(PAGE_SIZE)),
            self.journal.make_durable,
        )
        for call in inactive_calls:
            with self.assertRaises(DatabaseError):
                call()
        self.assertFalse(self.journal.has_page("items.tdb", 0))
        self.assertIsNone(self.journal.original_page_count("items.tdb"))

        self.journal.begin()
        self.assertTrue(self.journal.is_active)
        invalid_calls = (
            self.journal.begin,
            lambda: self.journal.record_page("items.tdb", 0, b"too short"),
            lambda: self.journal.record_page("", 0, bytes(PAGE_SIZE)),
            lambda: self.journal.record_file_size("items.tdb", -1),
        )
        for call in invalid_calls:
            with self.assertRaises(DatabaseError):
                call()
        self.journal.record_file_size("items.tdb", 3)

        # finish 之后文件被删除、内存状态被清空，并且可以重复调用
        self.journal.finish()
        self.assertFalse(self.journal.is_active)
        self.assertFalse(self.journal.journal_path.exists())
        self.assertIsNone(self.journal.original_page_count("items.tdb"))
        self.journal.finish()

        # close 只释放句柄、保留文件，相当于崩溃后遗留下来的日志，它会挡住新事务
        self.journal.begin()
        self.journal.record_file_size("items.tdb", 3)
        self.journal.close()
        leftover_bytes = self.journal.journal_path.read_bytes()
        with self.assertRaises(DatabaseError):
            self.journal.begin()
        self.assertEqual(self.journal.journal_path.read_bytes(), leftover_bytes)

        # 没有进行中的事务时，finish 只负责删除遗留的日志文件
        self.journal.finish()
        self.assertFalse(self.journal.journal_path.exists())
        self.journal.begin()

        with self.assertRaises(DatabaseError):
            UndoJournal(self.data_dir, durable="yes")  # type: ignore[arg-type]

    def test_file_size_and_pages_are_recorded_only_once(self) -> None:
        self.journal.begin()
        self.journal.record_file_size("items.tdb", 3)
        self.journal.record_file_size("items.tdb", 9)
        self.assertEqual(self.journal.original_page_count("items.tdb"), 3)
        self.journal.record_page("items.tdb", 0, make_page(0, "first"))
        self.assertTrue(self.journal.has_page("items.tdb", 0))
        self.journal.make_durable()
        size_after_first_record = self.journal.journal_path.stat().st_size

        self.journal.record_file_size("items.tdb", 5)
        self.journal.record_page("items.tdb", 0, make_page(0, "second"))
        self.journal.make_durable()
        self.assertEqual(self.journal.journal_path.stat().st_size, size_after_first_record)

    def test_restore_writes_back_images_and_truncates_files(self) -> None:
        # 两个数据文件，其中一个文件名含中文，验证日志按文件名区分并正确编码
        other_path = self.data_dir / "学生.tdb"
        write_data_file(self.data_path, "old")
        write_data_file(other_path, "old")
        with DiskManager(self.data_path) as first, DiskManager(other_path) as second:
            self.journal.begin()
            self.journal.record_file_size("items.tdb", 3)
            self.journal.record_page("items.tdb", 1, first.read_page(1))
            self.journal.record_file_size("学生.tdb", 3)
            self.journal.record_page("学生.tdb", 2, second.read_page(2))
            self.journal.make_durable()

            # 模拟事务已经改了页，并让第一个文件多出两页
            first.write_page(1, make_page(1, "new-1"))
            first.allocate_page()
            first.allocate_page()
            second.write_page(2, make_page(2, "new-2"))

        self.assertEqual(restore_from_journal(self.data_dir), 2)
        self.assertEqual(read_page_texts(self.data_path), ["old-0", "old-1", "old-2"])
        self.assertEqual(read_page_texts(other_path), ["old-0", "old-1", "old-2"])
        # 还原只改数据文件，删除日志由 finish 负责
        self.assertTrue(self.journal.journal_path.exists())

    def test_damaged_tail_records_are_ignored(self) -> None:
        write_data_file(self.data_path, "old")
        with DiskManager(self.data_path) as disk_manager:
            self.journal.begin()
            for page_id in range(3):
                self.journal.record_page("items.tdb", page_id, disk_manager.read_page(page_id))
        self.journal.close()
        journal_bytes = self.journal.journal_path.read_bytes()
        record_size = (len(journal_bytes) - JOURNAL_HEADER_BYTES) // 3
        middle_record_start = JOURNAL_HEADER_BYTES + record_size
        corrupted_middle = bytearray(journal_bytes)
        corrupted_middle[middle_record_start + 100] ^= 0xFF

        # 每种损坏情况对应能还原的页数：读到损坏记录就停，只还原它前面的页
        cases = {
            "最后一条只写了一半": (journal_bytes[:-100], 2),
            "最后只剩半个记录头": (journal_bytes[: middle_record_start + record_size + 3], 2),
            "最后一条校验码不对": (journal_bytes[:-1] + bytes([journal_bytes[-1] ^ 0xFF]), 2),
            "中间一条损坏则后面都不用": (bytes(corrupted_middle), 1),
        }
        for name, (damaged_bytes, expected_pages) in cases.items():
            with self.subTest(name):
                # 每次都从“三页都已被事务改掉”的数据文件开始还原
                write_data_file(self.data_path, "new")
                self.journal.journal_path.write_bytes(damaged_bytes)
                self.assertEqual(restore_from_journal(self.data_dir), expected_pages)
                expected_texts = [
                    f"old-{index}" if index < expected_pages else f"new-{index}"
                    for index in range(3)
                ]
                self.assertEqual(read_page_texts(self.data_path), expected_texts)

    def test_missing_or_broken_journal_restores_nothing(self) -> None:
        write_data_file(self.data_path, "new")
        self.assertEqual(restore_from_journal(self.data_dir), 0)

        broken_journals = (b"", b"TD", b"XXXX\x01\x00\x00\x00" + bytes(100))
        for broken_bytes in broken_journals:
            with self.subTest(broken_bytes=broken_bytes):
                self.journal.journal_path.write_bytes(broken_bytes)
                self.assertEqual(restore_from_journal(self.data_dir), 0)
                self.assertEqual(read_page_texts(self.data_path), ["new-0", "new-1", "new-2"])

    def test_make_durable_syncs_only_when_there_are_new_records(self) -> None:
        self.journal.begin()
        with mock.patch("touchdb.storage.journal.os.fsync") as fake_fsync:
            self.journal.make_durable()
            self.assertEqual(fake_fsync.call_count, 0)
            self.journal.record_file_size("items.tdb", 3)
            self.journal.make_durable()
            self.journal.make_durable()
            self.assertEqual(fake_fsync.call_count, 1)
            self.journal.record_page("items.tdb", 0, make_page(0, "old"))
            self.journal.make_durable()
            self.assertEqual(fake_fsync.call_count, 2)

        # durable=False 时从不 fsync，但记录仍要写进文件，进程崩溃后才读得到
        self.journal.finish()
        quick_journal = UndoJournal(self.data_dir, durable=False)
        self.addCleanup(quick_journal.close)
        quick_journal.begin()
        quick_journal.record_file_size("items.tdb", 3)
        with mock.patch("touchdb.storage.journal.os.fsync") as fake_fsync:
            quick_journal.make_durable()
        self.assertEqual(fake_fsync.call_count, 0)
        self.assertGreater(quick_journal.journal_path.stat().st_size, JOURNAL_HEADER_BYTES)


class TestDiskManagerJournalHooks(unittest.TestCase):
    """验证事务进行中覆盖页之前先备份旧镜像，而没有日志或事务未开始时行为不变。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.data_dir = Path(temp_dir.name)
        self.data_path = self.data_dir / "items.tdb"
        self.journal = UndoJournal(self.data_dir)
        self.addCleanup(self.journal.close)
        self.disk_manager = DiskManager(self.data_path)
        self.addCleanup(self.disk_manager.close)
        self.disk_manager.attach_journal(self.journal)
        fill_pages(self.disk_manager, 3, "old")

    def roll_back(self) -> None:
        """按日志还原数据文件，并让 DiskManager 重新读取文件状态。"""
        restore_from_journal(self.data_dir)
        self.disk_manager.reload()

    def test_without_active_transaction_behaviour_is_unchanged(self) -> None:
        # 挂了日志但事务没开始：写页、分配、释放都不产生日志
        self.disk_manager.write_page(1, make_page(1, "changed"))
        self.disk_manager.deallocate_page(self.disk_manager.allocate_page())
        self.disk_manager.journal_page(0)
        self.assertFalse(self.journal.journal_path.exists())
        stats = self.disk_manager.stats()
        self.assertEqual(
            (stats["total_pages"], stats["free_pages"], stats["write_count"], stats["alloc_count"]),
            (4, 1, 4, 4),
        )

        # 完全没挂过日志的 DiskManager 也能正常使用这些方法
        with DiskManager(self.data_dir / "plain.tdb") as plain_manager:
            plain_manager.write_page(plain_manager.allocate_page(), make_page(0, "plain"))
            plain_manager.journal_page(0)
            self.assertEqual(page_text(plain_manager, 0), "plain")

    def test_old_image_is_durable_before_data_page_is_overwritten(self) -> None:
        old_image = self.disk_manager.read_page(1)
        self.journal.begin()

        data_page_when_synced: list[bytes] = []
        real_make_durable = self.journal.make_durable

        def spy_make_durable() -> None:
            # 日志落盘的这一刻，数据文件里的第 1 页必须还是旧内容
            data_page_when_synced.append(self.data_path.read_bytes()[PAGE_SIZE : 2 * PAGE_SIZE])
            real_make_durable()

        with mock.patch.object(self.journal, "make_durable", spy_make_durable):
            self.disk_manager.write_page(1, make_page(1, "new-1"))
        self.assertEqual(data_page_when_synced, [old_image])
        self.assertEqual(page_text(self.disk_manager, 1), "new-1")

        # write_page 返回时日志已经在文件里，不用等 finish 就能还原
        self.roll_back()
        self.assertEqual(page_text(self.disk_manager, 1), "old-1")

    def test_each_page_is_journaled_once_and_first_image_is_kept(self) -> None:
        self.journal.begin()
        self.disk_manager.write_page(1, make_page(1, "first change"))
        size_after_first_write = self.journal.journal_path.stat().st_size
        self.disk_manager.write_page(1, make_page(1, "second change"))
        self.assertEqual(self.journal.journal_path.stat().st_size, size_after_first_write)

        self.roll_back()
        self.assertEqual(page_text(self.disk_manager, 1), "old-1")

    def test_pages_added_in_transaction_are_truncated_without_images(self) -> None:
        self.journal.begin()
        added_page_ids = [self.disk_manager.allocate_page() for _ in range(2)]
        self.assertEqual(added_page_ids, [3, 4])
        for page_id in added_page_ids:
            self.disk_manager.write_page(page_id, make_page(page_id, "added"))
            self.assertFalse(self.journal.has_page("items.tdb", page_id))
        self.assertEqual(self.journal.original_page_count("items.tdb"), 3)
        self.assertEqual(self.disk_manager.num_pages(), 5)

        self.roll_back()
        self.assertEqual(self.disk_manager.num_pages(), 3)
        self.assertEqual(self.data_path.stat().st_size, 3 * PAGE_SIZE)

    def test_deallocate_and_reuse_are_undone_and_free_pages_rescanned(self) -> None:
        self.journal.begin()
        self.disk_manager.deallocate_page(1)
        self.roll_back()
        self.assertEqual(self.disk_manager.free_pages, set())
        self.assertEqual(page_text(self.disk_manager, 1), "old-1")

        # 事务前就空闲的页在事务里被复用，回滚后应重新变回空闲页
        self.journal.finish()
        self.disk_manager.deallocate_page(1)
        self.journal.begin()
        self.assertEqual(self.disk_manager.allocate_page(), 1)
        self.disk_manager.write_page(1, make_page(1, "reused"))
        self.roll_back()
        self.assertEqual(self.disk_manager.free_pages, {1})

    def test_journal_page_backs_up_without_writing_data(self) -> None:
        self.journal.begin()
        data_before = self.data_path.read_bytes()
        self.disk_manager.journal_page(2)
        self.disk_manager.journal_page(2)
        self.assertTrue(self.journal.has_page("items.tdb", 2))
        self.assertEqual(self.data_path.read_bytes(), data_before)
        for bad_page_id in (3, -1, True):
            with self.assertRaises(DatabaseError):
                self.disk_manager.journal_page(bad_page_id)

        # 批量备份并落盘之后真正写页，不会再追加日志记录
        self.journal.make_durable()
        size_after_backup = self.journal.journal_path.stat().st_size
        self.disk_manager.write_page(2, make_page(2, "changed"))
        self.assertEqual(self.journal.journal_path.stat().st_size, size_after_backup)

    def test_reload_rereads_page_count_and_free_pages(self) -> None:
        self.disk_manager.deallocate_page(2)
        with self.data_path.open("r+b") as other_handle:
            other_handle.seek(0, os.SEEK_END)
            other_handle.write(bytes(2 * PAGE_SIZE))
            other_handle.seek(0)
            other_handle.write(bytes(PAGE_SIZE))
            other_handle.seek(2 * PAGE_SIZE)
            other_handle.write(make_page(2, "restored-2"))

        self.disk_manager.reload()
        self.assertEqual(self.disk_manager.num_pages(), 5)
        self.assertEqual(self.disk_manager.free_pages, {0, 3, 4})
        self.assertEqual(page_text(self.disk_manager, 2), "restored-2")
        self.assertEqual([self.disk_manager.allocate_page() for _ in range(4)], [0, 3, 4, 5])

        self.disk_manager.close()
        with self.assertRaises(DatabaseError):
            self.disk_manager.reload()


if __name__ == "__main__":
    unittest.main()
