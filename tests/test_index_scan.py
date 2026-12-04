"""IndexScan 索引扫描算子测试。"""

from pathlib import Path
import tempfile
import unittest

from touchdb.catalog import Column, DataType, IndexDefinition, Row, TableSchema
from touchdb.errors import DatabaseError
from touchdb.execution.expressions import compile_expression
from touchdb.execution.index_scan import IndexScan
from touchdb.execution.operators import Filter, Scan
from touchdb.index import BPlusTree, IndexManager
from touchdb.parser import parse_sql
from touchdb.storage import CatalogStorage

PEOPLE_SCHEMA = TableSchema(
    name="people",
    columns=(
        Column("id", DataType.INTEGER, nullable=False),
        Column("age", DataType.INTEGER),
        Column("name", DataType.TEXT),
    ),
)
AGE_COLUMN_INDEX = 1
NAME_COLUMN_INDEX = 2


def make_people_rows(count: int) -> list[Row]:
    """生成测试行：age 在 0~12 间循环、有大量重复，每第 8 行的 age 为 NULL。"""
    rows: list[Row] = []
    for number in range(1, count + 1):
        age = None if number % 8 == 0 else (number * 7) % 13
        rows.append((number, age, f"name{(number * 5) % 11:02d}"))
    return rows


class TestIndexScan(unittest.TestCase):
    """验证索引扫描的等值、范围、无界、空结果、重复键、惰性与回表行为。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        storage = CatalogStorage(Path(temp_dir.name), pool_size=8)
        self.addCleanup(storage.close)
        storage.create_table(PEOPLE_SCHEMA)
        self.heap = storage.get_heap("people")
        self.rows = make_people_rows(60)
        self.rids = [self.heap.insert_row(row) for row in self.rows]
        # 阶数取较小的 4，几十行数据就能让树分裂出多层
        self.manager = IndexManager(storage, order=4)
        self.id_tree = self.build_tree("idx_id", "id", unique=True)
        self.age_tree = self.build_tree("idx_age", "age")
        self.name_tree = self.build_tree("idx_name", "name")

    def build_tree(
        self, index_name: str, column_name: str, unique: bool = False
    ) -> BPlusTree:
        """在 people 表上建一个索引并返回它的 B+ 树。"""
        definition = IndexDefinition(index_name, "people", column_name, unique)
        return self.manager.create_index(definition).tree

    def filtered_table_scan(self, where_sql: str, key_index: int) -> list[Row]:
        """全表扫描加 WHERE 过滤，再按索引列稳定排序，就是索引扫描应有的输出。"""
        statement = parse_sql(f"SELECT * FROM people WHERE {where_sql}")
        predicate = compile_expression(statement.args["where"].this, PEOPLE_SCHEMA)
        matching_rows = list(Filter(Scan(self.heap.iter_rows()), predicate))
        return sorted(matching_rows, key=lambda row: row[key_index])

    def test_range_scan_matches_filtered_table_scan(self) -> None:
        cases = [
            (3, 9, True, True, "age >= 3 AND age <= 9"),
            (3, 9, False, True, "age > 3 AND age <= 9"),
            (3, 9, True, False, "age >= 3 AND age < 9"),
            (3, 9, False, False, "age > 3 AND age < 9"),
            (None, 4, True, True, "age <= 4"),
            (None, 4, True, False, "age < 4"),
            (8, None, True, True, "age >= 8"),
            (8, None, False, True, "age > 8"),
            (5, 5, True, True, "age = 5"),
            (2.5, 7.5, True, True, "age >= 2.5 AND age <= 7.5"),
        ]
        for low, high, low_inclusive, high_inclusive, where_sql in cases:
            with self.subTest(where=where_sql):
                scan = IndexScan(
                    self.heap, self.age_tree, low, high, low_inclusive, high_inclusive
                )
                expected_rows = self.filtered_table_scan(where_sql, AGE_COLUMN_INDEX)
                self.assertTrue(expected_rows)
                self.assertEqual(list(scan), expected_rows)

    def test_text_index_range_scan_matches_filtered_table_scan(self) -> None:
        scan = IndexScan(self.heap, self.name_tree, "name03", "name07", True, False)
        where_sql = "name >= 'name03' AND name < 'name07'"
        expected_rows = self.filtered_table_scan(where_sql, NAME_COLUMN_INDEX)
        self.assertTrue(expected_rows)
        self.assertEqual(list(scan), expected_rows)

    def test_equality_returns_every_row_with_the_duplicate_key(self) -> None:
        scan = IndexScan(self.heap, self.age_tree, 5, 5)
        expected_rows = [row for row in self.rows if row[AGE_COLUMN_INDEX] == 5]
        self.assertGreater(len(expected_rows), 1)
        self.assertEqual(list(scan), expected_rows)
        # 同一个算子对象可以重复迭代，每次都重新查树
        self.assertEqual(list(scan), expected_rows)

    def test_unique_index_equality_returns_the_single_row(self) -> None:
        scan = IndexScan(self.heap, self.id_tree, 7, 7)
        self.assertEqual(list(scan), [self.rows[6]])

    def test_unbounded_scan_returns_rows_with_a_key_in_key_order(self) -> None:
        rows_with_age = [row for row in self.rows if row[AGE_COLUMN_INDEX] is not None]
        expected_rows = sorted(rows_with_age, key=lambda row: row[AGE_COLUMN_INDEX])
        self.assertEqual(list(IndexScan(self.heap, self.age_tree)), expected_rows)
        # age 为 NULL 的行不在索引里，所以不会出现
        self.assertLess(len(expected_rows), len(self.rows))

    def test_empty_results(self) -> None:
        empty_scans = {
            "key does not exist": IndexScan(self.heap, self.age_tree, 13, 13),
            "above the largest key": IndexScan(self.heap, self.age_tree, 20, None),
            "below the smallest key": IndexScan(self.heap, self.age_tree, None, -1),
            "low greater than high": IndexScan(self.heap, self.age_tree, 9, 3),
            "open at low": IndexScan(self.heap, self.age_tree, 5, 5, low_inclusive=False),
            "open at high": IndexScan(self.heap, self.age_tree, 5, 5, high_inclusive=False),
        }
        for label, scan in empty_scans.items():
            with self.subTest(label):
                self.assertEqual(list(scan), [])

    def test_tree_is_queried_on_first_next_not_on_iter(self) -> None:
        iterator = iter(IndexScan(self.heap, self.age_tree, 5, 5))
        # 迭代器创建之后才新增一行：只有第一次 next() 才查树，这一行才会出现在结果里
        late_row = (100, 5, "late")
        late_rid = self.heap.insert_row(late_row)
        self.manager.add_row("people", late_row, late_rid)
        self.assertIn(late_row, list(iterator))

    def test_entry_pointing_to_deleted_row_is_skipped(self) -> None:
        # 只删表堆、不动索引，模拟索引里残留了一条没有对应行的条目
        self.heap.delete_row(self.rids[6])
        scan = IndexScan(self.heap, self.id_tree, 5, 9)
        expected_rows = [self.rows[position] for position in (4, 5, 7, 8)]
        self.assertEqual(list(scan), expected_rows)

    def test_bound_of_incompatible_type_raises_database_error(self) -> None:
        with self.assertRaises(DatabaseError):
            list(IndexScan(self.heap, self.age_tree, "abc", None))


if __name__ == "__main__":
    unittest.main()
