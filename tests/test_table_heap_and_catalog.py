"""TableHeap、CatalogStorage 与数据库引擎集成测试。"""

from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import unittest

from touchdb import Database, DatabaseError
from touchdb.catalog import Column, DataType, TableSchema
from touchdb.storage import CatalogStorage, MAX_RECORD_SIZE, RID, TableHeap


class TestTableHeapAndCatalog(unittest.TestCase):
    """验证 TableHeap 分页扩展、跨页更新、低缓存扫描与 Catalog 持久化。"""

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

    def test_multipage_expansion_and_small_cache_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tdb_path = Path(tmp_dir) / "students.tdb"
            rows = [(idx, f"user-{idx}-" + ("x" * 420), float(idx)) for idx in range(30)]

            with TableHeap.create(self.schema, tdb_path, pool_size=2) as heap:
                rids = [heap.insert_row(row) for row in rows]
                self.assertGreaterEqual(heap.page_file.page_count, 4)
                self.assertGreater(len({rid.page_id for rid in rids}), 2)
                heap.flush()

            # 以 pool_size=1 重开并遍历全部多页
            with TableHeap.open(self.schema, tdb_path, pool_size=1) as reopened:
                self.assertEqual(list(reopened.iter_rows_with_rid()), list(zip(rids, rows)))
                self.assertEqual(list(reopened.iter_rows()), rows)

    def test_get_delete_cross_page_update_and_drop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tdb_path = Path(tmp_dir) / "items.tdb"
            initial_rows = [(idx, f"item-{idx}-" + ("a" * 450), 10.0) for idx in range(12)]

            with TableHeap.create(self.schema, tdb_path, pool_size=4) as heap:
                rids = [heap.insert_row(row) for row in initial_rows]
                self.assertGreaterEqual(len({rid.page_id for rid in rids}), 2)

                # 1. get_row 正常读取与越界报错
                self.assertEqual(heap.get_row(rids[0]), initial_rows[0])
                with self.assertRaises(DatabaseError):
                    heap.get_row(RID(0, 999))

                # 2. 原地缩小更新保留原 RID
                shrunk_row = (1, "short", 20.0)
                same_rid = heap.update_row(rids[1], shrunk_row)
                self.assertEqual(same_rid, rids[1])
                self.assertEqual(heap.get_row(rids[1]), shrunk_row)

                # 3. 扩容更新删旧插新并返回新 RID
                big_row = (0, "expanded-" + ("z" * 2400), 99.5)
                old_rid = rids[0]
                moved_rid = heap.update_row(old_rid, big_row)
                self.assertNotEqual(moved_rid, old_rid)
                self.assertGreater(moved_rid.page_id, old_rid.page_id)
                self.assertIsNone(heap.get_row(old_rid))
                self.assertEqual(heap.get_row(moved_rid), big_row)

                # 4. 逻辑删除
                target_del_rid = rids[2]
                self.assertTrue(heap.delete_row(target_del_rid))
                self.assertFalse(heap.delete_row(target_del_rid))
                self.assertIsNone(heap.get_row(target_del_rid))

                # 5. 超出单页上限的行直接拦截
                too_large = (999, "b" * (MAX_RECORD_SIZE + 50), 0.0)
                with self.assertRaises(DatabaseError):
                    heap.insert_row(too_large)
                with self.assertRaises(DatabaseError):
                    heap.update_row(moved_rid, too_large)

                expected_rows = [shrunk_row, *initial_rows[3:], big_row]
                self.assertEqual(sorted(heap.iter_rows()), sorted(expected_rows))
                heap.flush()

            reopened = TableHeap.open(self.schema, tdb_path, pool_size=4)
            self.assertEqual(sorted(reopened.iter_rows()), sorted(expected_rows))
            reopened.drop()
            self.assertFalse(tdb_path.exists())

    def test_catalog_storage_reopen_and_error_cleanup(self) -> None:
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

            # 启动时若某表 .tdb 缺失，应报错并关闭前面已打开的句柄（Windows 不留锁）
            with CatalogStorage(data_dir, pool_size=4) as catalog:
                catalog.create_table(schema_b)
            (data_dir / "Students.tdb").unlink()
            with self.assertRaises(DatabaseError):
                CatalogStorage(data_dir, pool_size=4)

    def test_database_multipage_persistence_and_insert_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with Database(tmp_dir, pool_size=2) as db:
                db.execute("CREATE TABLE logs (id INTEGER NOT NULL, payload TEXT);")
                values_sql = ", ".join(
                    f"({idx}, '{"p" * 450}-{idx}')" for idx in range(20)
                )
                insert_res = db.execute(f"INSERT INTO logs VALUES {values_sql};")
                self.assertEqual(insert_res.affected_rows, 20)
                self.assertGreaterEqual(db.storage.get_heap("logs").page_file.page_count, 3)

                # 同一批 INSERT 后半行超页上限时，整批记录均应回滚
                oversized_text = "x" * (MAX_RECORD_SIZE + 20)
                with self.assertRaises(DatabaseError):
                    db.execute(
                        f"INSERT INTO logs VALUES (999, 'partial'), (1000, '{oversized_text}');"
                    )
                self.assertEqual(db.execute("SELECT id FROM logs WHERE id >= 999;").rows, [])

            with Database(tmp_dir, pool_size=2) as reopened:
                self.assertEqual(len(reopened.execute("SELECT id FROM logs;").rows), 20)
                self.assertEqual(
                    len(reopened.execute("SELECT id FROM logs WHERE id >= 10;").rows), 10
                )


if __name__ == "__main__":
    unittest.main()
