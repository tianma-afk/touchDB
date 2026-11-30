"""Tests for Day 6 Part 2: TableHeap, CatalogStorage, and Database engine integration."""

from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import unittest

from touchdb import Database, DatabaseError
from touchdb.catalog import Column, DataType, TableSchema
from touchdb.storage import CatalogStorage, RID, TableHeap
from touchdb.storage.slotted_page import INVALID_PAGE_ID, MAX_RECORD_SIZE


class TestTableHeapAndCatalog(unittest.TestCase):
    """验证 TableHeap 分页扩展、跨页更新、低池扫描、Catalog 恢复与缓冲池命中统计。"""

    def setUp(self) -> None:
        self.schema = TableSchema(
            name="Students",
            columns=(
                Column("id", DataType.INTEGER, nullable=False),
                Column("name", DataType.TEXT),
                Column("score", DataType.REAL),
            ),
        )

    def test_rid_frozen_and_ordered(self) -> None:
        rid_a = RID(0, 1)
        rid_b = RID(0, 2)
        rid_c = RID(1, 0)
        self.assertLess(rid_a, rid_b)
        self.assertLess(rid_b, rid_c)
        self.assertEqual(len({rid_a, RID(0, 1), rid_c}), 2)
        with self.assertRaises(FrozenInstanceError):
            rid_a.slot_id = 9  # type: ignore[misc]

    def test_multipage_expansion_and_pool_size_two_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tdb_path = Path(tmp_dir) / "students.tdb"
            rows = [(idx, f"user-{idx}-" + ("x" * 420), float(idx)) for idx in range(30)]

            with TableHeap.create(self.schema, tdb_path, pool_size=2) as heap:
                rids = [heap.insert_row(row) for row in rows]
                self.assertGreater(len({rid.page_id for rid in rids}), 2)
                self.assertEqual(heap.first_page_id, 0)
                self.assertEqual(heap.tail_page_id, rids[-1].page_id)
                self.assertEqual(heap.buffer_pool.stats()["pinned_pages"], 0)

                stats_list = heap.page_stats_list()
                self.assertGreaterEqual(len(stats_list), 4)
                for index, page_stat in enumerate(stats_list):
                    if index < len(stats_list) - 1:
                        self.assertEqual(
                            page_stat["next_page_id"],
                            stats_list[index + 1]["page_id"],
                        )
                    else:
                        self.assertEqual(page_stat["next_page_id"], INVALID_PAGE_ID)
                heap.flush()

            # 以 pool_size=2 重开并遍历多页，验证尾页恢复且过程/中断均无 pin 泄漏
            with TableHeap.open(
                self.schema, tdb_path, first_page_id=0, pool_size=2
            ) as reopened:
                self.assertEqual(reopened.tail_page_id, rids[-1].page_id)
                self.assertEqual(reopened.buffer_pool.stats()["pinned_pages"], 0)

                scanned = list(reopened.iter_rows_with_rid())
                self.assertEqual(scanned, list(zip(rids, rows)))
                self.assertEqual(list(reopened.iter_rows()), rows)
                self.assertEqual(reopened.buffer_pool.stats()["pinned_pages"], 0)

                # 中途提前停止迭代也不应遗留 pin
                iterator = reopened.iter_rows_with_rid()
                first_rid, first_row = next(iterator)
                self.assertEqual((first_rid, first_row), (rids[0], rows[0]))
                self.assertEqual(reopened.buffer_pool.stats()["pinned_pages"], 0)
                iterator.close()
                self.assertEqual(reopened.buffer_pool.stats()["pinned_pages"], 0)

    def test_get_delete_cross_page_update_and_drop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tdb_path = Path(tmp_dir) / "items.tdb"
            initial_rows = [(idx, f"item-{idx}-" + ("a" * 450), 10.0) for idx in range(12)]

            with TableHeap.create(self.schema, tdb_path, pool_size=4) as heap:
                rids = [heap.insert_row(row) for row in initial_rows]
                self.assertGreaterEqual(len({rid.page_id for rid in rids}), 2)

                # 1. get_row 正常读取与越界 RID 报错且不泄漏 pin
                self.assertEqual(heap.get_row(rids[0]), initial_rows[0])
                with self.assertRaises(DatabaseError):
                    heap.get_row(RID(0, 999))
                self.assertEqual(heap.buffer_pool.stats()["pinned_pages"], 0)

                # 2. 原地缩小更新保留原 RID
                shrunk_row = (1, "short", 20.0)
                same_rid = heap.update_row(rids[1], shrunk_row)
                self.assertEqual(same_rid, rids[1])
                self.assertEqual(heap.get_row(rids[1]), shrunk_row)

                # 3. 跨页扩容更新：首页空间不足时删旧插新并返回新 RID
                big_row = (0, "expanded-" + ("z" * 2400), 99.5)
                old_rid = rids[0]
                moved_rid = heap.update_row(old_rid, big_row)
                self.assertNotEqual(moved_rid, old_rid)
                self.assertGreater(moved_rid.page_id, old_rid.page_id)
                self.assertIsNone(heap.get_row(old_rid))
                self.assertEqual(heap.get_row(moved_rid), big_row)

                # 4. 逻辑删除与空间复用
                target_del_rid = rids[2]
                self.assertTrue(heap.delete_row(target_del_rid))
                self.assertFalse(heap.delete_row(target_del_rid))
                self.assertIsNone(heap.get_row(target_del_rid))

                # 5. 超出单页上限的行直接拦截，不破坏既有页数据或泄漏 pin
                too_large = (999, "b" * (MAX_RECORD_SIZE + 50), 0.0)
                with self.assertRaises(DatabaseError):
                    heap.insert_row(too_large)
                with self.assertRaises(DatabaseError):
                    heap.update_row(moved_rid, too_large)
                self.assertEqual(heap.buffer_pool.stats()["pinned_pages"], 0)

                expected_rows = [
                    shrunk_row,
                    *initial_rows[3:],
                    big_row,
                ]
                self.assertEqual(sorted(heap.iter_rows()), sorted(expected_rows))
                heap.flush()

            # 重开验证删除与跨页更新全部持久化，随后测试 drop() 删除磁盘文件
            reopened = TableHeap.open(self.schema, tdb_path, first_page_id=0, pool_size=4)
            self.assertEqual(sorted(reopened.iter_rows()), sorted(expected_rows))
            reopened.drop()
            self.assertFalse(tdb_path.exists())

    def test_catalog_storage_recovery_stats_and_error_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir)
            schema_a = self.schema
            schema_b = TableSchema(
                name="Courses",
                columns=(
                    Column("cid", DataType.INTEGER, nullable=False),
                    Column("title", DataType.TEXT, nullable=False),
                ),
            )

            with CatalogStorage(data_dir, pool_size=4) as catalog:
                entry_a = catalog.create_table(schema_a)
                entry_b = catalog.create_table(schema_b)
                self.assertEqual(catalog.list_tables(), ["Courses", "Students"])
                self.assertTrue(catalog.has_table("students"))
                self.assertIs(catalog.get_heap("STUDENTS"), entry_a.heap)
                self.assertEqual(catalog.get_schema("courses"), schema_b)

                entry_a.heap.insert_row((1, "Alice", 95.0))
                entry_b.heap.insert_row((101, "Databases"))
                catalog.flush()

                summary = catalog.stats()
                self.assertEqual(summary["table_count"], 2)
                self.assertEqual(summary["total_pages"], 2)
                self.assertIn("Students", summary["tables"])
                self.assertIn("Courses", summary["tables"])

            # 重启恢复两张表的数据与元数据
            with CatalogStorage(data_dir, pool_size=4) as reopened:
                self.assertEqual(reopened.list_tables(), ["Courses", "Students"])
                self.assertEqual(
                    list(reopened.get_heap("students").iter_rows()),
                    [(1, "Alice", 95.0)],
                )
                self.assertEqual(
                    list(reopened.get_heap("courses").iter_rows()),
                    [(101, "Databases")],
                )

                self.assertTrue(reopened.drop_table("Courses"))
                self.assertFalse((data_dir / "Courses.tdb").exists())
                self.assertFalse(reopened.drop_table("Courses", if_exists=True))
                with self.assertRaises(DatabaseError):
                    reopened.drop_table("Courses")

            # 验证启动阶段若后续表 .tdb 缺失，会自动关闭前面已打开的表句柄（Windows 下不残留文件锁）
            with CatalogStorage(data_dir, pool_size=4) as catalog:
                catalog.create_table(schema_b)
            (data_dir / "Students.tdb").unlink()
            with self.assertRaises(DatabaseError):
                CatalogStorage(data_dir, pool_size=4)

    def test_database_buffer_pool_hits_and_insert_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with Database(tmp_dir, pool_size=8) as db:
                db.execute(
                    "CREATE TABLE logs (id INTEGER NOT NULL, payload TEXT);"
                )
                # 插入多条较长记录跨越多个 4KB 页
                values_sql = ", ".join(
                    f"({idx}, '{"p" * 450}-{idx}')" for idx in range(20)
                )
                insert_res = db.execute(f"INSERT INTO logs VALUES {values_sql};")
                self.assertEqual(insert_res.affected_rows, 20)

                heap = db.storage.get_heap("logs")
                self.assertGreaterEqual(len(heap.page_stats_list()), 3)

                # 同一批 INSERT 后半行超页上限时，整批记录均应回滚
                oversized_text = "x" * (MAX_RECORD_SIZE + 20)
                with self.assertRaises(DatabaseError):
                    db.execute(
                        f"INSERT INTO logs VALUES (999, 'partial'), (1000, '{oversized_text}');"
                    )
                count_res = db.execute("SELECT id FROM logs WHERE id >= 999;")
                self.assertEqual(count_res.rows, [])

            # 重启后验证两次连续 SELECT 的缓冲池命中率统计：第二次 hit_count 增加且 read_count 不变
            with Database(tmp_dir, pool_size=8) as reopened:
                first_select = reopened.execute("SELECT id FROM logs;")
                self.assertEqual(len(first_select.rows), 20)
                stats_after_first = reopened.storage.stats()
                self.assertEqual(stats_after_first["pinned_pages"], 0)

                second_select = reopened.execute("SELECT id FROM logs WHERE id >= 10;")
                self.assertEqual(len(second_select.rows), 10)
                stats_after_second = reopened.storage.stats()

                self.assertGreater(
                    stats_after_second["hit_count"],
                    stats_after_first["hit_count"],
                )
                self.assertEqual(
                    stats_after_second["read_count"],
                    stats_after_first["read_count"],
                )
                self.assertEqual(stats_after_second["pinned_pages"], 0)


if __name__ == "__main__":
    unittest.main()
