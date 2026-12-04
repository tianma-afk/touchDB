"""索引选择函数 choose_index_access 的测试。"""

from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import unittest

from sqlglot import exp

from touchdb.catalog import Column, DataType, IndexDefinition, TableSchema
from touchdb.execution.expressions import compile_expression
from touchdb.execution.index_scan import IndexScan
from touchdb.execution.operators import Filter, Scan
from touchdb.index import IndexManager
from touchdb.parser import parse_sql
from touchdb.planner.index_selection import IndexAccess, choose_index_access
from touchdb.storage import CatalogStorage

STUDENT_SCHEMA = TableSchema(
    name="Students",
    columns=(
        Column("id", DataType.INTEGER, nullable=False),
        Column("name", DataType.TEXT),
        Column("age", DataType.INTEGER),
        Column("score", DataType.REAL),
        Column("active", DataType.BOOLEAN),
    ),
)
COURSE_SCHEMA = TableSchema(name="Courses", columns=(Column("age", DataType.INTEGER),))


def split_conjuncts(expression: exp.Expression) -> list[exp.Expression]:
    """把 WHERE 表达式按 AND 拆成条件列表，规划器交给索引选择的就是这种列表。"""
    if isinstance(expression, exp.And):
        return split_conjuncts(expression.this) + split_conjuncts(expression.expression)
    return [expression]


class TestChooseIndexAccess(unittest.TestCase):
    """验证条件识别、类型兼容检查、索引选择规则，以及索引扫描结果是正确结果的超集。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        storage = CatalogStorage(Path(temp_dir.name), pool_size=8)
        self.addCleanup(storage.close)
        storage.create_table(STUDENT_SCHEMA)
        storage.create_table(COURSE_SCHEMA)
        self.heap = storage.get_heap("Students")
        for number in range(1, 41):
            age = None if number % 7 == 0 else 15 + number % 10
            self.heap.insert_row((number, f"s{number:02d}", age, number / 2, number % 2 == 0))
        self.manager = IndexManager(storage, order=4)
        self.conjuncts: list[exp.Expression] = []

    def create_index(
        self, index_name: str, column_name: str, table_name: str = "Students"
    ) -> None:
        self.manager.create_index(IndexDefinition(index_name, table_name, column_name))

    def create_indexes(self, *column_names: str) -> None:
        """给每一列各建一个名为 idx_<列名> 的索引。"""
        for column_name in column_names:
            self.create_index(f"idx_{column_name}", column_name)

    def choose(self, where_sql: str, alias: str | None = None) -> IndexAccess | None:
        """解析 WHERE 并按 AND 拆开后选索引；拆出的条件节点存在 self.conjuncts 里供比对。"""
        statement = parse_sql(f"SELECT * FROM Students WHERE {where_sql}")
        self.conjuncts = split_conjuncts(statement.args["where"].this)
        return choose_index_access(
            "Students", alias, STUDENT_SCHEMA, self.conjuncts, self.manager
        )

    def assert_access(
        self, where_sql: str, index_name: str, bounds: tuple, description: str
    ) -> IndexAccess:
        """检查选中的索引、(low, high, low_inclusive, high_inclusive) 和描述文字。"""
        access = self.choose(where_sql)
        self.assertIsNotNone(access, where_sql)
        self.assertIs(access.index, self.manager.get_index(index_name))
        actual_bounds = (access.low, access.high, access.low_inclusive, access.high_inclusive)
        self.assertEqual(actual_bounds, bounds)
        self.assertEqual(access.description, description)
        return access

    def assert_not_used(self, *where_sqls: str) -> None:
        """检查这些 WHERE 都用不上索引。"""
        for where_sql in where_sqls:
            with self.subTest(where=where_sql):
                self.assertIsNone(self.choose(where_sql))

    def test_recognized_condition_forms(self) -> None:
        self.create_indexes("id", "name", "age", "score", "active")
        cases = [
            ("id = 5", "idx_id", (5, 5, True, True), "id = 5"),
            ("age > 5", "idx_age", (5, None, False, True), "age > 5"),
            ("age >= 5", "idx_age", (5, None, True, True), "age >= 5"),
            ("age < 9", "idx_age", (None, 9, True, False), "age < 9"),
            ("age <= 9", "idx_age", (None, 9, True, True), "age <= 9"),
            ("age >= 18 AND age < 30", "idx_age", (18, 30, True, False), "age >= 18 AND age < 30"),
            ("age BETWEEN 18 AND 30", "idx_age", (18, 30, True, True), "age >= 18 AND age <= 30"),
            # 常量写在左边，比较方向要翻转
            ("5 < age", "idx_age", (5, None, False, True), "age > 5"),
            ("5 <= age", "idx_age", (5, None, True, True), "age >= 5"),
            ("5 > age", "idx_age", (None, 5, True, False), "age < 5"),
            ("5 >= age", "idx_age", (None, 5, True, True), "age <= 5"),
            ("5 = age", "idx_age", (5, 5, True, True), "age = 5"),
            # 负数、小数；整数列可以和小数比较，小数列可以和整数比较
            ("age >= -5", "idx_age", (-5, None, True, True), "age >= -5"),
            ("age = 1.5", "idx_age", (1.5, 1.5, True, True), "age = 1.5"),
            ("score < 2.5", "idx_score", (None, 2.5, True, False), "score < 2.5"),
            ("score = 3", "idx_score", (3, 3, True, True), "score = 3"),
            # 字符串（含单引号转义）和布尔
            ("name = 'Alice'", "idx_name", ("Alice", "Alice", True, True), "name = 'Alice'"),
            ("name > 'O''Brien'", "idx_name", ("O'Brien", None, False, True), "name > 'O''Brien'"),
            ("active = TRUE", "idx_active", (True, True, True, True), "active = TRUE"),
            ("active = FALSE", "idx_active", (False, False, True, True), "active = FALSE"),
        ]
        for where_sql, index_name, bounds, description in cases:
            with self.subTest(where=where_sql):
                self.assert_access(where_sql, index_name, bounds, description)

    def test_conditions_are_the_where_nodes_actually_used(self) -> None:
        self.create_indexes("id", "age")
        cases = [
            ("id = 5", (0,)),
            ("age >= 18 AND age < 30", (0, 1)),
            ("age BETWEEN 18 AND 30", (0,)),
            ("age > 3 AND age = 5", (1,)),
            # 同一侧有多个边界时只取第一个
            ("age > 1 AND age > 5 AND age < 10 AND age < 8", (0, 2)),
        ]
        for where_sql, positions in cases:
            with self.subTest(where=where_sql):
                access = self.choose(where_sql)
                self.assertEqual(len(access.conditions), len(positions))
                for node, position in zip(access.conditions, positions):
                    self.assertIs(node, self.conjuncts[position])

    def test_only_first_bound_of_each_side_is_used(self) -> None:
        self.create_indexes("age")
        self.assert_access(
            "age > 1 AND age > 5 AND age < 10 AND age < 8",
            "idx_age",
            (1, 10, False, False),
            "age > 1 AND age < 10",
        )

    def test_equality_beats_range_even_if_range_index_name_is_smaller(self) -> None:
        self.create_indexes("age", "id")
        self.assert_access("age > 5 AND id = 7", "idx_id", (7, 7, True, True), "id = 7")

    def test_same_priority_prefers_smaller_index_name(self) -> None:
        # 名字大的索引先创建，证明依据的是名字顺序而不是创建顺序
        self.create_index("idx_id", "id")
        self.create_index("b_age", "age")
        self.create_index("a_age", "age")
        self.assert_access("id = 1 AND age = 20", "a_age", (20, 20, True, True), "age = 20")
        self.assert_access("id > 1 AND age > 20", "a_age", (20, None, False, True), "age > 20")

    def test_incompatible_constant_type_is_not_used(self) -> None:
        self.create_indexes("age", "name", "score", "active")
        self.assert_not_used(
            "age = 'abc'", "name = 5", "score = 'x'", "active = 1", "age = TRUE",
            "age BETWEEN 1 AND 'x'",
        )
        # 类型不兼容的条件被忽略，其余兼容的条件照常使用
        self.assert_access("age > 'x' AND age < 30", "idx_age", (None, 30, True, False), "age < 30")

    def test_null_constant_is_not_used(self) -> None:
        self.create_indexes("age")
        self.assert_not_used("age = NULL", "age > NULL", "age BETWEEN NULL AND 5", "age IS NULL")

    def test_column_without_index_is_not_used(self) -> None:
        self.create_indexes("age")
        self.assert_not_used("id = 5", "score > 1")
        self.assert_access("score > 1 AND age = 3", "idx_age", (3, 3, True, True), "age = 3")

    def test_unsupported_condition_forms_are_not_used(self) -> None:
        self.create_indexes("age")
        self.assert_not_used(
            "age <> 5", "age + 1 = 6", "age = id", "age IN (1, 2)", "NOT age = 5",
            "age = 1 OR age = 2", "NOT age BETWEEN 1 AND 5", "5 = 5",
        )

    def test_qualified_columns(self) -> None:
        self.create_indexes("age")
        cases = [("age = 5", None), ("AGE = 5", None), ("students.age = 5", None),
                 ("s.age = 5", "s"), ("Students.age = 5", "s")]
        for where_sql, alias in cases:
            with self.subTest(where=where_sql, alias=alias):
                access = self.choose(where_sql, alias)
                self.assertEqual((access.low, access.high), (5, 5))
        self.assertIsNone(self.choose("s.age = 5"))
        self.assertIsNone(self.choose("other.age = 5", alias="s"))

    def test_description_uses_column_name_from_index_definition(self) -> None:
        self.create_index("idx_age", "AGE")
        self.assert_access("age > 3", "idx_age", (3, None, False, True), "AGE > 3")

    def test_returns_none_without_usable_index(self) -> None:
        self.assert_not_used("age = 5")
        # 只有别的表有索引时，这张表也没有可用索引
        self.create_index("idx_course_age", "age", table_name="Courses")
        self.assert_not_used("age = 5")
        self.create_indexes("age")
        self.assertIsNone(choose_index_access("Students", None, STUDENT_SCHEMA, [], self.manager))

    def test_access_is_frozen(self) -> None:
        self.create_indexes("age")
        access = self.choose("age = 5")
        with self.assertRaises(FrozenInstanceError):
            access.low = 6

    def test_index_scan_returns_superset_of_matching_rows(self) -> None:
        self.create_indexes("age")
        for where_sql in [
            "age = 20",
            "age >= 18 AND age < 22",
            "20 > age",
            "age BETWEEN 17 AND 19",
            "age > 16 AND age > 18 AND age < 24 AND age < 21",
            "age >= 18 AND id < 20",
            "age >= 2.5",
        ]:
            with self.subTest(where=where_sql):
                access = self.choose(where_sql)
                scan = IndexScan(
                    self.heap, access.index.tree, access.low, access.high,
                    access.low_inclusive, access.high_inclusive,
                )
                predicate = compile_expression(
                    parse_sql(f"SELECT * FROM Students WHERE {where_sql}").args["where"].this,
                    STUDENT_SCHEMA,
                )
                # 索引取出的行再经过完整 WHERE 过滤，结果必须和全表扫描过滤完全一致
                expected_rows = list(Filter(Scan(self.heap.iter_rows()), predicate))
                self.assertTrue(expected_rows)
                self.assertEqual(sorted(Filter(scan, predicate)), sorted(expected_rows))


if __name__ == "__main__":
    unittest.main()
