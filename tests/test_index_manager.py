"""索引管理器测试。"""

import json
from pathlib import Path
import tempfile
import unittest

from touchdb.catalog import Column, DataType, IndexDefinition, Row, TableSchema
from touchdb.errors import DatabaseError
from touchdb.index import IndexManager, TableIndex
from touchdb.storage import CatalogStorage, RID

STUDENT_SCHEMA = TableSchema(
    name="Students",
    columns=(
        Column("id", DataType.INTEGER, nullable=False),
        Column("name", DataType.TEXT),
        Column("score", DataType.REAL),
    ),
)
COURSE_SCHEMA = TableSchema(name="Courses", columns=(Column("cid", DataType.INTEGER),))


def make_student_rows(count: int) -> list[Row]:
    """生成学生行：score 在 0~22 间循环（会重复），每第 10 行的 name 和 score 为 NULL。"""
    rows: list[Row] = []
    for number in range(1, count + 1):
        if number % 10 == 0:
            rows.append((number, None, None))
        else:
            rows.append((number, f"s{number}", float(number % 23)))
    return rows


class TestIndexManager(unittest.TestCase):
    """验证索引管理器的建索引、同步维护、重建、删除与重启恢复。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.data_dir = Path(temp_dir.name)
        self.storage = self.open_storage()
        self.storage.create_table(STUDENT_SCHEMA)
        self.storage.create_table(COURSE_SCHEMA)
        # 阶数取较小的 4，几十行数据就能让树分裂出多层
        self.manager = IndexManager(self.storage, order=4)

    def open_storage(self) -> CatalogStorage:
        storage = CatalogStorage(self.data_dir, pool_size=8)
        self.addCleanup(storage.close)
        return storage

    def create_index(
        self, name: str, table_name: str, column_name: str, unique: bool = False
    ) -> TableIndex:
        """用给定参数在索引管理器中创建一个索引。"""
        definition = IndexDefinition(name, table_name, column_name, unique)
        return self.manager.create_index(definition)

    def insert_rows(self, rows: list[Row]) -> list[RID]:
        """直接写入学生表堆而不经过索引管理器，模拟建索引之前就存在的数据。"""
        heap = self.storage.get_heap("students")
        return [heap.insert_row(row) for row in rows]

    def insert_indexed_row(self, row: Row) -> RID:
        """写入学生表堆并同步更新索引，流程与 INSERT 语句一致。"""
        rid = self.storage.get_heap("students").insert_row(row)
        self.manager.add_row("students", row, rid)
        return rid

    def saved_index_names(self) -> list[str]:
        text = (self.data_dir / "indexes.json").read_text(encoding="utf-8")
        return [entry["name"] for entry in json.loads(text)["indexes"]]

    def test_index_on_existing_rows_matches_table_scan(self) -> None:
        rows = make_student_rows(60)
        rids = self.insert_rows(rows)
        index = self.create_index("idx_score", "students", "SCORE")
        tree = index.tree

        self.assertIsInstance(index, TableIndex)
        self.assertEqual(index.column_index, 2)
        self.assertGreater(tree.height, 2)
        # 等值与范围查询的结果必须和直接扫描表一致
        expected_equal = [rid for rid, row in zip(rids, rows) if row[2] == 3.0]
        self.assertEqual(tree.search(3.0), expected_equal)
        expected_range = sorted(
            (row[2], rid)
            for rid, row in zip(rids, rows)
            if row[2] is not None and 2.0 <= row[2] < 5.0
        )
        self.assertEqual(tree.range_search(2.0, 5.0, include_high=False), expected_range)
        # 60 行里有 6 行 score 为 NULL，它们不进入索引
        self.assertEqual(tree.size, 54)
        self.assertEqual(tree.search(None), [])

    def test_unique_index_creation_fails_on_duplicates_and_leaves_nothing(self) -> None:
        self.insert_rows(make_student_rows(30))
        with self.assertRaises(DatabaseError):
            self.create_index("uq_col", "students", "score", unique=True)
        self.assertEqual(self.manager.list_definitions(), [])
        self.assertFalse((self.data_dir / "indexes.json").exists())

        # 失败后索引名没有被占用；name 列没有重复值（只有多个 NULL），可以建成功
        index = self.create_index("uq_col", "students", "name", unique=True)
        self.assertTrue(index.tree.unique)
        self.assertEqual(index.tree.size, 27)

    def test_add_row_is_all_or_nothing_across_indexes(self) -> None:
        # 索引按名字顺序依次更新：a_score 先加入，b_id 冲突后必须撤销 a_score 里刚加的条目
        self.create_index("a_score", "students", "score")
        self.create_index("b_id", "students", "id", unique=True)
        first_rid = self.insert_indexed_row((1, "Alice", 90.0))

        clash_row = (1, "Eve", 60.0)
        clash_rid = self.storage.get_heap("students").insert_row(clash_row)
        with self.assertRaises(DatabaseError) as context:
            self.manager.add_row("students", clash_row, clash_rid)

        self.assertIn("b_id", str(context.exception))
        self.assertEqual(self.manager.get_index("a_score").tree.search(60.0), [])
        self.assertEqual(self.manager.get_index("b_id").tree.search(1), [first_rid])
        self.assertEqual([summary["entry_count"] for summary in self.manager.stats()], [1, 1])

    def test_remove_row_updates_every_index(self) -> None:
        by_id = self.create_index("idx_id", "students", "id", unique=True)
        by_name = self.create_index("idx_name", "students", "name")
        row = (1, "Alice", 90.0)
        rid = self.insert_indexed_row(row)
        other_rid = self.insert_indexed_row((2, "Alice", 80.0))

        self.manager.remove_row("students", row, rid)
        self.assertEqual(by_id.tree.search(1), [])
        self.assertEqual(by_name.tree.search("Alice"), [other_rid])

        # 重复删除、删除键为 NULL 的行都不报错；唯一键释放后可以重新加入
        self.manager.remove_row("students", row, rid)
        self.manager.remove_row("students", (3, None, None), RID(0, 9))
        self.insert_indexed_row((1, "Zed", 50.0))
        self.assertEqual(len(by_id.tree), 2)

    def test_rebuild_table_follows_current_heap_contents(self) -> None:
        rids = self.insert_rows(make_student_rows(30))
        index = self.create_index("idx_id", "students", "id", unique=True)

        # 绕过管理器直接改表堆，让索引变成过期状态
        heap = self.storage.get_heap("students")
        heap.delete_row(rids[0])
        new_rid = heap.insert_row((100, "late", 1.0))
        self.assertEqual(index.tree.search(100), [])

        self.manager.rebuild_table("STUDENTS")
        self.assertEqual(index.tree.search(1), [])
        self.assertEqual(index.tree.search(100), [new_rid])
        self.assertEqual(index.tree.size, 30)

    def test_drop_index_and_drop_table_indexes(self) -> None:
        self.create_index("idx_id", "students", "id")
        self.create_index("idx_name", "students", "name")
        self.create_index("idx_cid", "courses", "cid")

        self.assertTrue(self.manager.drop_index("IDX_NAME"))
        self.assertFalse(self.manager.drop_index("idx_name", if_exists=True))
        with self.assertRaises(DatabaseError):
            self.manager.drop_index("idx_name")

        self.manager.drop_table_indexes("STUDENTS")
        self.manager.drop_table_indexes("no_such_table")
        self.assertEqual(self.manager.indexes_of_table("students"), [])
        self.assertEqual(self.saved_index_names(), ["idx_cid"])

    def test_indexes_are_rebuilt_from_saved_definitions_after_restart(self) -> None:
        rows = make_student_rows(40)
        rids = self.insert_rows(rows)
        self.create_index("idx_成绩", "Students", "score")
        self.create_index("uq_id", "Students", "id", unique=True)
        saved_text = (self.data_dir / "indexes.json").read_text(encoding="utf-8")
        self.assertIn('"name": "idx_成绩"', saved_text)
        self.assertEqual(
            json.loads(saved_text)["indexes"][1],
            {"name": "uq_id", "table": "Students", "column": "id", "unique": True},
        )
        self.storage.close()

        reopened = IndexManager(self.open_storage(), order=4)
        self.assertEqual(
            reopened.list_definitions(),
            [
                IndexDefinition("idx_成绩", "Students", "score"),
                IndexDefinition("uq_id", "Students", "id", unique=True),
            ],
        )
        expected_equal = [rid for rid, row in zip(rids, rows) if row[2] == 3.0]
        self.assertEqual(reopened.get_index("idx_成绩").tree.search(3.0), expected_equal)
        self.assertEqual(reopened.get_index("uq_id").tree.search(7), [rids[6]])
        # 重建出来的唯一索引仍然拦截重复键
        with self.assertRaises(DatabaseError):
            reopened.add_row("students", (7, "again", 1.0), RID(9, 9))

    def test_definitions_of_missing_tables_are_discarded_on_startup(self) -> None:
        self.create_index("idx_id", "students", "id")
        self.create_index("idx_cid", "courses", "cid")
        # 直接删表而不通知索引管理器，模拟删表后进程还没清理索引就退出
        self.storage.drop_table("Courses")
        self.storage.close()

        reopened = IndexManager(self.open_storage(), order=4)
        definitions = reopened.list_definitions()
        self.assertEqual([definition.name for definition in definitions], ["idx_id"])
        self.assertEqual(self.saved_index_names(), ["idx_id"])

    def test_invalid_requests_raise_database_error(self) -> None:
        self.create_index("idx_id", "students", "id")
        rejected_arguments = [
            ("idx_ghost", "ghosts", "id"),  # 表不存在
            ("idx_age", "students", "age"),  # 列不存在
            ("IDX_ID", "courses", "cid"),  # 与已有索引重名（不区分大小写）
        ]
        for arguments in rejected_arguments:
            with self.assertRaises(DatabaseError):
                self.create_index(*arguments)
        with self.assertRaises(DatabaseError):
            self.manager.get_index("missing")
        with self.assertRaises(DatabaseError):
            self.manager.drop_index("missing")
        for empty_name_arguments in [("", "t", "c"), ("i", "", "c"), ("i", "t", "")]:
            with self.assertRaises(DatabaseError):
                IndexDefinition(*empty_name_arguments)
        self.assertEqual(self.saved_index_names(), ["idx_id"])

    def test_lookups_ignore_case_and_stats_describe_each_tree(self) -> None:
        self.insert_rows(make_student_rows(40))
        by_name = self.create_index("idx_name", "students", "name")
        by_id = self.create_index("Idx_Id", "students", "id", unique=True)

        self.assertIs(self.manager.get_index("IDX_NAME"), by_name)
        self.assertIs(self.manager.find_index_on_column("STUDENTS", "ID"), by_id)
        self.assertIsNone(self.manager.find_index_on_column("students", "score"))
        self.assertIsNone(self.manager.find_index_on_column("courses", "id"))
        self.assertEqual(self.manager.indexes_of_table("Students"), [by_id, by_name])
        definitions = self.manager.list_definitions()
        self.assertEqual([definition.name for definition in definitions], ["Idx_Id", "idx_name"])

        id_stats, name_stats = self.manager.stats()
        self.assertEqual(id_stats["name"], "Idx_Id")
        self.assertEqual((id_stats["table"], id_stats["column"]), ("students", "id"))
        self.assertTrue(id_stats["unique"])
        self.assertEqual(id_stats["height"], by_id.tree.height)
        self.assertEqual(id_stats["entry_count"], 40)
        self.assertEqual(name_stats["entry_count"], 36)

    def test_corrupted_index_file_is_rejected(self) -> None:
        for content in ["not json", "[]", '{"indexes": 5}', '{"indexes": [{}]}']:
            (self.data_dir / "indexes.json").write_text(content, encoding="utf-8")
            with self.assertRaises(DatabaseError):
                IndexManager(self.storage)


if __name__ == "__main__":
    unittest.main()
