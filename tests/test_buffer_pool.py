"""Tests for Day 6 Part 1: BufferPoolManager and LRU page replacement."""

from pathlib import Path
import tempfile
import unittest

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.buffer_pool import BufferFrame, BufferPoolManager
from touchdb.storage.disk_manager import DiskManager
from touchdb.storage.row_codec import decode_row, encode_row
from touchdb.storage.slotted_page import INVALID_PAGE_ID


class TestBufferPoolManager(unittest.TestCase):
    """验证缓冲池的命中率统计、LRU 淘汰与脏页写回、Pin 保护和刷盘持久化。"""

    def setUp(self) -> None:
        self.schema = TableSchema(
            name="students",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("name", DataType.TEXT),
                Column("score", DataType.REAL),
            ),
        )

    def test_init_validation_and_empty_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "init.tdb"
            with DiskManager(db_path) as dm:
                for bad_size in (0, -3, True, "4"):
                    with self.subTest(bad_size=bad_size):
                        with self.assertRaises(DatabaseError):
                            BufferPoolManager(dm, pool_size=bad_size)  # type: ignore[arg-type]

                with self.assertRaises(DatabaseError):
                    BufferPoolManager(None, pool_size=4)  # type: ignore[arg-type]

                bpm = BufferPoolManager(dm, pool_size=4)
                self.assertEqual(bpm.hit_rate(), 0.0)
                self.assertEqual(
                    bpm.stats(),
                    {
                        "pool_size": 4,
                        "cached_pages": 0,
                        "pinned_pages": 0,
                        "dirty_pages": 0,
                        "hit_count": 0,
                        "miss_count": 0,
                        "hit_rate": 0.0,
                        "evict_count": 0,
                        "flush_count": 0,
                    },
                )
                bpm.close()

    def test_new_page_fetch_hit_miss_and_hit_rate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "hits.tdb"
            with DiskManager(db_path) as dm:
                bpm = BufferPoolManager(dm, pool_size=2)

                p0 = bpm.new_page(next_page_id=1)
                p1 = bpm.new_page()
                self.assertEqual((p0.page_id, p1.page_id), (0, 1))
                self.assertEqual(p0.next_page_id, 1)
                self.assertEqual(p1.next_page_id, INVALID_PAGE_ID)

                # new_page 初始状态为 pin_count=1 且 is_dirty=True
                frame0 = bpm._frames[0]
                self.assertIsInstance(frame0, BufferFrame)
                self.assertEqual(frame0.pin_count, 1)
                self.assertTrue(frame0.is_dirty)

                # 命中缓存中的页会递增 hit_count 与 pin_count
                fetched0 = bpm.fetch_page(0)
                self.assertIs(fetched0, p0)
                self.assertEqual(bpm._frames[0].pin_count, 2)
                self.assertEqual(bpm.hit_count, 1)
                self.assertEqual(bpm.miss_count, 0)
                self.assertEqual(bpm.hit_rate(), 1.0)

                # 先标脏再以 is_dirty=False 解锁，脏标记必须保留
                bpm.unpin_page(0, is_dirty=True)
                self.assertEqual(bpm._frames[0].pin_count, 1)
                self.assertTrue(bpm._frames[0].is_dirty)
                bpm.unpin_page(0, is_dirty=False)
                self.assertEqual(bpm._frames[0].pin_count, 0)
                self.assertTrue(bpm._frames[0].is_dirty)

                bpm.unpin_page(1, is_dirty=True)

                # 创建第 3 页触发淘汰页 0，之后再次 fetch_page(0) 触发未命中并淘汰页 1
                p2 = bpm.new_page()
                self.assertEqual(p2.page_id, 2)
                bpm.unpin_page(2, is_dirty=True)
                self.assertNotIn(0, bpm._frames)
                self.assertEqual(dm.read_count, 0)

                reloaded0 = bpm.fetch_page(0)
                self.assertEqual(reloaded0.page_id, 0)
                self.assertEqual(reloaded0.next_page_id, 1)
                self.assertEqual(dm.read_count, 1)
                self.assertEqual(bpm.hit_count, 1)
                self.assertEqual(bpm.miss_count, 1)
                self.assertAlmostEqual(bpm.hit_rate(), 0.5)

                # 未修改的干净页被淘汰时不应重复触发磁盘写入
                bpm.unpin_page(0, is_dirty=False)
                writes_before_clean_evict = dm.write_count
                flushes_before_clean_evict = bpm.flush_count
                # 先再访问一次页 2 使其成为 MRU，保证页 0（干净页）成为 LRU 被淘汰
                bpm.fetch_page(2)
                bpm.unpin_page(2, is_dirty=False)
                bpm.fetch_page(1)
                self.assertNotIn(0, bpm._frames)
                self.assertEqual(dm.write_count, writes_before_clean_evict)
                self.assertEqual(bpm.flush_count, flushes_before_clean_evict)
                self.assertEqual(bpm.hit_count, 2)
                self.assertEqual(bpm.miss_count, 2)
                self.assertAlmostEqual(bpm.hit_rate(), 0.5)
                bpm.close()

    def test_lru_eviction_order_and_dirty_writeback_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "lru.tdb"
            with DiskManager(db_path) as dm:
                bpm = BufferPoolManager(dm, pool_size=2)

                p0 = bpm.new_page()
                p0.insert_record(encode_row(self.schema, (1, "张三", 91.5)))
                p1 = bpm.new_page()
                p1.insert_record(encode_row(self.schema, (2, "李四", 88.0)))

                # 按 p0 -> p1 顺序 unpin，此时 LRU 队列为 [0, 1]
                bpm.unpin_page(0, is_dirty=True)
                bpm.unpin_page(1, is_dirty=True)

                # 重新 fetch 并 unpin 页 0，刷新其热度，LRU 队列变为 [1, 0]
                self.assertIs(bpm.fetch_page(0), p0)
                bpm.unpin_page(0, is_dirty=False)
                self.assertEqual(list(bpm._evictable.keys()), [1, 0])

                # 插入新页 2 时应淘汰最久未用的页 1（并自动写回其脏数据），页 0 保留
                p2 = bpm.new_page()
                p2.insert_record(encode_row(self.schema, (3, "王五", 96.0)))
                bpm.unpin_page(2, is_dirty=True)

                self.assertIn(0, bpm._frames)
                self.assertNotIn(1, bpm._frames)
                self.assertIn(2, bpm._frames)
                self.assertEqual(bpm.evict_count, 1)
                self.assertEqual(bpm.flush_count, 1)
                self.assertEqual(dm.write_count, 1)

                bpm.close()

            # 用全新 DiskManager + BufferPoolManager 重开文件，验证被淘汰脏页与其余页均已落盘
            with DiskManager(db_path) as reopened_dm:
                reopened_bpm = BufferPoolManager(reopened_dm, pool_size=4)
                restored0 = reopened_bpm.fetch_page(0)
                restored1 = reopened_bpm.fetch_page(1)
                restored2 = reopened_bpm.fetch_page(2)

                self.assertEqual(
                    [decode_row(self.schema, rec) for _, rec in restored0.iter_records()],
                    [(1, "张三", 91.5)],
                )
                self.assertEqual(
                    [decode_row(self.schema, rec) for _, rec in restored1.iter_records()],
                    [(2, "李四", 88.0)],
                )
                self.assertEqual(
                    [decode_row(self.schema, rec) for _, rec in restored2.iter_records()],
                    [(3, "王五", 96.0)],
                )
                reopened_bpm.close()

    def test_pin_protection_unpin_errors_and_delete_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "pins.tdb"
            with DiskManager(db_path) as dm:
                # 先落盘 3 个页，再使用 pool_size=2 测试加载第 3 页时的 pin 保护
                setup_bpm = BufferPoolManager(dm, pool_size=4)
                for idx in range(3):
                    page = setup_bpm.new_page()
                    page.insert_record(encode_row(self.schema, (idx + 1, f"user-{idx}", float(idx))))
                    setup_bpm.unpin_page(page.page_id, is_dirty=True)
                setup_bpm.close()

                bpm = BufferPoolManager(dm, pool_size=2)
                bpm.fetch_page(0)
                bpm.fetch_page(1)
                # 再对页 0 多 pin 一次，验证必须全部 unpin 才允许淘汰
                bpm.fetch_page(0)

                # 全部页处于 pin 状态时，加载第 pool_size + 1 页或新建页都会抛出 DatabaseError
                with self.assertRaises(DatabaseError):
                    bpm.fetch_page(2)
                pages_before = dm.num_pages()
                with self.assertRaises(DatabaseError):
                    bpm.new_page()
                self.assertEqual(dm.num_pages(), pages_before)

                # 仅 unpin 页 0 一次（pin_count=1）仍不可淘汰
                bpm.unpin_page(0)
                with self.assertRaises(DatabaseError):
                    bpm.fetch_page(2)

                # 再 unpin 页 0 一次（pin_count=0）后，立即恢复可加载页 2
                bpm.unpin_page(0)
                page2 = bpm.fetch_page(2)
                self.assertEqual(
                    [decode_row(self.schema, rec) for _, rec in page2.iter_records()],
                    [(3, "user-2", 2.0)],
                )
                self.assertNotIn(0, bpm._frames)

                # delete_page 阻止删除仍被 pin 的页（当前页 1、页 2 均被 pin）
                with self.assertRaises(DatabaseError):
                    bpm.delete_page(1)
                with self.assertRaises(DatabaseError):
                    bpm.delete_page(2)

                # unpin 后重复或非法 unpin_page 抛出 DatabaseError
                bpm.unpin_page(1)
                with self.assertRaises(DatabaseError):
                    bpm.unpin_page(1)
                with self.assertRaises(DatabaseError):
                    bpm.unpin_page(0)
                with self.assertRaises(DatabaseError):
                    bpm.unpin_page(99)
                with self.assertRaises(DatabaseError):
                    bpm.unpin_page(True)  # type: ignore[arg-type]

                # unpin 后的页可以安全 delete_page，磁盘随即释放该页号并可被后续 new_page 复用
                bpm.delete_page(1)
                self.assertNotIn(1, bpm._frames)
                self.assertNotIn(1, bpm._evictable)
                with self.assertRaises(DatabaseError):
                    bpm.fetch_page(1)
                self.assertEqual(dm.free_page_count(), 1)

                # 页 0 不在缓冲池中，delete_page 也应能直接释放磁盘页
                bpm.delete_page(0)
                self.assertEqual(dm.free_page_count(), 2)

                bpm.unpin_page(2)
                reused = bpm.new_page()
                self.assertEqual(reused.page_id, 0)
                bpm.close()

    def test_flush_page_flush_all_pages_and_close_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "flush.tdb"
            with DiskManager(db_path) as dm:
                bpm = BufferPoolManager(dm, pool_size=4)

                p0 = bpm.new_page(next_page_id=1)
                slot0 = p0.insert_record(encode_row(self.schema, (10, "Alice", 99.0)))
                slot1 = p0.insert_record(encode_row(self.schema, (20, "Bob", 77.5)))
                p0.delete_record(slot0)
                p0.update_record(slot1, encode_row(self.schema, (20, "Bob-Updated", 85.0)))

                p1 = bpm.new_page()
                p1.insert_record(encode_row(self.schema, (30, "Carol", None)))
                bpm.unpin_page(p1.page_id, is_dirty=True)

                p2 = bpm.new_page()
                p2.insert_record(encode_row(self.schema, (40, None, 60.0)))

                # 单独刷盘 p2：首次返回 True，再次刷非脏页或不存在页返回 False
                self.assertTrue(bpm.flush_page(p2.page_id))
                self.assertFalse(bpm.flush_page(p2.page_id))
                self.assertFalse(bpm.flush_page(999))
                self.assertFalse(bpm.flush_page(True))  # type: ignore[arg-type]

                # flush_all_pages 写回剩余所有脏页（包含仍被 pin 的 p0 和已 unpin 的 p1）
                self.assertEqual(bpm.flush_all_pages(), 2)
                stats = bpm.stats()
                self.assertEqual(stats["cached_pages"], 3)
                self.assertEqual(stats["pinned_pages"], 2)
                self.assertEqual(stats["dirty_pages"], 0)
                self.assertEqual(stats["flush_count"], 3)
                self.assertEqual(dm.write_count, 3)

                # 再修改 p0 并通过 unpin_page 标脏（不手动 flush），直接依赖 close() 落盘
                p0.insert_record(encode_row(self.schema, (50, "Dave", 92.0)))
                bpm.unpin_page(p0.page_id, is_dirty=True)
                self.assertEqual(bpm.stats()["dirty_pages"], 1)
                bpm.close()
                # close() 幂等
                bpm.close()
                with self.assertRaises(DatabaseError):
                    bpm.fetch_page(0)

            # 若底层 DiskManager 已先关闭，再调用 close() 也不应重复报错
            dm_closed = DiskManager(db_path)
            bpm_late = BufferPoolManager(dm_closed, pool_size=2)
            p_temp = bpm_late.new_page()
            p_temp.insert_record(encode_row(self.schema, (99, "Temp", 0.0)))
            dm_closed.close()
            bpm_late.close()

            # 最终新开 DiskManager + BufferPoolManager 校验已 flush 记录无损（未落的 p_temp 保持空闲）
            with DiskManager(db_path) as verify_dm:
                with BufferPoolManager(verify_dm, pool_size=4) as verify_bpm:
                    rp0 = verify_bpm.fetch_page(0)
                    rp1 = verify_bpm.fetch_page(1)
                    rp2 = verify_bpm.fetch_page(2)

                    self.assertEqual(rp0.next_page_id, 1)
                    self.assertEqual(
                        [(sid, decode_row(self.schema, rec)) for sid, rec in rp0.iter_records()],
                        [(0, (50, "Dave", 92.0)), (1, (20, "Bob-Updated", 85.0))],
                    )
                    self.assertEqual(
                        [decode_row(self.schema, rec) for _, rec in rp1.iter_records()],
                        [(30, "Carol", None)],
                    )
                    self.assertEqual(
                        [decode_row(self.schema, rec) for _, rec in rp2.iter_records()],
                        [(40, None, 60.0)],
                    )

    def test_pool_size_one_eviction_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "single.tdb"
            with DiskManager(db_path) as dm:
                with BufferPoolManager(dm, pool_size=1) as bpm:
                    p0 = bpm.new_page()
                    p0.insert_record(encode_row(self.schema, (1, "One", 10.0)))
                    with self.assertRaises(DatabaseError):
                        bpm.new_page()

                    bpm.unpin_page(0, is_dirty=True)
                    p1 = bpm.new_page()
                    p1.insert_record(encode_row(self.schema, (2, "Two", 20.0)))
                    self.assertEqual(bpm.evict_count, 1)
                    self.assertEqual(bpm.flush_count, 1)

                    bpm.unpin_page(1, is_dirty=True)
                    restored0 = bpm.fetch_page(0)
                    self.assertEqual(
                        [decode_row(self.schema, rec) for _, rec in restored0.iter_records()],
                        [(1, "One", 10.0)],
                    )
