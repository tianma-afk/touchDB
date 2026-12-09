"""PageFile（4KB 分页文件与轻量 LRU 缓存）的单元测试。"""

from pathlib import Path
import tempfile
import unittest

from touchdb.errors import DatabaseError
from touchdb.storage.page_file import PageFile
from touchdb.storage.slotted_page import PAGE_SIZE


class TestPageFile(unittest.TestCase):
    """验证 PageFile 的建页、LRU 淘汰写回、重开持久化与异常校验。"""

    def test_create_allocate_flush_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test.tdb"
            with PageFile(db_path, cache_size=4) as pf:
                self.assertEqual(pf.page_count, 0)
                p0 = pf.new_page()
                p1 = pf.new_page()
                self.assertEqual((p0.page_id, p1.page_id), (0, 1))
                self.assertEqual(pf.page_count, 2)

                p0.insert_record(b"hello")
                pf.mark_dirty(0)
                p1.insert_record(b"world")
                pf.mark_dirty(1)
                pf.flush()

            self.assertEqual(db_path.stat().st_size, 2 * PAGE_SIZE)

            with PageFile(db_path, cache_size=4) as reopened:
                self.assertEqual(reopened.page_count, 2)
                self.assertEqual(reopened.get_page(0).get_record(0), b"hello")
                self.assertEqual(reopened.get_page(1).get_record(0), b"world")

    def test_lru_eviction_writes_dirty_pages_and_supports_cache_size_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "lru.tdb"
            with PageFile(db_path, cache_size=2) as pf:
                for i in range(4):
                    page = pf.new_page()
                    page.insert_record(f"page-{i}".encode())
                    pf.mark_dirty(i)

                # 访问全部 4 页（缓存容量仅 2），验证淘汰与重新加载不丢数据
                for i in range(4):
                    self.assertEqual(pf.get_page(i).get_record(0), f"page-{i}".encode())

            # cache_size=1 也能正常读写全部页
            with PageFile(db_path, cache_size=1) as tiny:
                for i in range(4):
                    page = tiny.get_page(i)
                    self.assertEqual(page.get_record(0), f"page-{i}".encode())
                    page.insert_record(f"extra-{i}".encode())
                    tiny.mark_dirty(i)

            with PageFile(db_path, cache_size=4) as verified:
                for i in range(4):
                    page = verified.get_page(i)
                    self.assertEqual(page.get_record(0), f"page-{i}".encode())
                    self.assertEqual(page.get_record(1), f"extra-{i}".encode())

    def test_validation_closed_state_and_delete_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_file = Path(tmp_dir) / "corrupt.tdb"
            bad_file.write_bytes(b"123")
            with self.assertRaises(DatabaseError):
                PageFile(bad_file)

            with self.assertRaises(DatabaseError):
                PageFile(Path(tmp_dir) / "ok.tdb", cache_size=0)

            db_path = Path(tmp_dir) / "dropme.tdb"
            pf = PageFile(db_path, cache_size=2)
            pf.new_page()
            with self.assertRaises(DatabaseError):
                pf.get_page(1)
            with self.assertRaises(DatabaseError):
                pf.get_page(-1)

            pf.delete_file()
            self.assertFalse(db_path.exists())
            with self.assertRaises(DatabaseError):
                pf.get_page(0)


if __name__ == "__main__":
    unittest.main()
