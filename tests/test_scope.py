"""Scope 与 TableSchema.resolve_column 的单元测试。"""

import unittest

import sqlglot

from touchdb.catalog import Column, DataType, Scope, ScopeTable, TableSchema
from touchdb.errors import DatabaseError
from touchdb.execution.expressions import ColumnResolver, Evaluator, compile_expression

STUDENTS = TableSchema(
    name="Students",
    columns=(
        Column("Id", DataType.INTEGER, nullable=False),
        Column("Name", DataType.TEXT),
        Column("ClassId", DataType.INTEGER),
    ),
)
CLASSES = TableSchema(
    name="Classes",
    columns=(
        Column("Id", DataType.INTEGER, nullable=False),
        Column("Title", DataType.TEXT),
    ),
)


class TestScopeConstruction(unittest.TestCase):
    """验证 Scope 的创建、追加表和别名重复检查。"""

    def test_of_table_defaults_alias_to_table_name(self) -> None:
        scope = Scope.of_table(STUDENTS)
        self.assertEqual(scope.tables, (ScopeTable("Students", STUDENTS, 0),))
        self.assertEqual(scope.width, 3)

    def test_of_table_with_alias(self) -> None:
        scope = Scope.of_table(STUDENTS, "s")
        self.assertEqual(scope.tables, (ScopeTable("s", STUDENTS, 0),))

    def test_with_table_places_new_table_after_existing_columns(self) -> None:
        base_scope = Scope.of_table(STUDENTS, "s")
        joined_scope = base_scope.with_table(CLASSES, "c")
        self.assertEqual(
            joined_scope.tables,
            (ScopeTable("s", STUDENTS, 0), ScopeTable("c", CLASSES, 3)),
        )
        self.assertEqual(joined_scope.width, 5)
        # with_table 返回新对象，原来的 Scope 保持不变
        self.assertEqual(base_scope.tables, (ScopeTable("s", STUDENTS, 0),))
        self.assertEqual(base_scope.width, 3)

    def test_same_table_can_appear_twice_with_different_aliases(self) -> None:
        scope = Scope.of_table(STUDENTS, "a").with_table(STUDENTS, "b")
        self.assertEqual([table.offset for table in scope.tables], [0, 3])

    def test_duplicate_alias_is_rejected_ignoring_case(self) -> None:
        scope = Scope.of_table(STUDENTS, "s")
        for duplicate_alias in ["s", "S"]:
            with self.subTest(alias=duplicate_alias):
                with self.assertRaisesRegex(DatabaseError, "Duplicate table alias"):
                    scope.with_table(CLASSES, duplicate_alias)

    def test_same_table_twice_without_alias_is_rejected(self) -> None:
        scope = Scope.of_table(STUDENTS)
        with self.assertRaisesRegex(DatabaseError, "Duplicate table alias 'Students'"):
            scope.with_table(STUDENTS)


class TestResolveColumn(unittest.TestCase):
    """验证列引用的解析：写不写表名、未知的表和列、有歧义的列。"""

    def setUp(self) -> None:
        self.single_scope = Scope.of_table(STUDENTS, "s")
        self.joined_scope = self.single_scope.with_table(CLASSES, "c")

    def test_unqualified_column_ignores_case(self) -> None:
        self.assertEqual(self.single_scope.resolve_column(None, "name"), 1)
        self.assertEqual(self.single_scope.resolve_column(None, "CLASSID"), 2)

    def test_empty_table_name_counts_as_unqualified(self) -> None:
        # SQLGlot 里没写表名的列，table 属性是空字符串而不是 None
        self.assertEqual(self.single_scope.resolve_column("", "Name"), 1)

    def test_qualified_column_uses_alias_ignoring_case(self) -> None:
        self.assertEqual(self.single_scope.resolve_column("s", "Name"), 1)
        self.assertEqual(self.single_scope.resolve_column("S", "name"), 1)

    def test_table_name_is_the_qualifier_when_there_is_no_alias(self) -> None:
        scope = Scope.of_table(STUDENTS)
        self.assertEqual(scope.resolve_column("students", "Name"), 1)

    def test_alias_hides_real_table_name(self) -> None:
        with self.assertRaisesRegex(DatabaseError, "Unknown table 'Students'"):
            self.single_scope.resolve_column("Students", "Name")

    def test_unknown_table_and_unknown_column(self) -> None:
        with self.assertRaisesRegex(DatabaseError, "Unknown table 'x'"):
            self.single_scope.resolve_column("x", "Name")
        with self.assertRaisesRegex(DatabaseError, "Unknown column 'Missing'"):
            self.single_scope.resolve_column(None, "Missing")
        with self.assertRaisesRegex(DatabaseError, "Unknown column 's.Missing'"):
            self.single_scope.resolve_column("s", "Missing")

    def test_unqualified_column_is_found_in_either_table(self) -> None:
        self.assertEqual(self.joined_scope.resolve_column(None, "Name"), 1)
        self.assertEqual(self.joined_scope.resolve_column(None, "Title"), 4)

    def test_qualified_column_picks_the_named_table(self) -> None:
        self.assertEqual(self.joined_scope.resolve_column("s", "Id"), 0)
        self.assertEqual(self.joined_scope.resolve_column("c", "Id"), 3)

    def test_ambiguous_unqualified_column(self) -> None:
        with self.assertRaisesRegex(DatabaseError, "Ambiguous column name 'Id'"):
            self.joined_scope.resolve_column(None, "Id")

    def test_column_missing_from_the_named_table(self) -> None:
        with self.assertRaisesRegex(DatabaseError, "Unknown column 'c.Name'"):
            self.joined_scope.resolve_column("c", "Name")

    def test_self_join_needs_a_qualifier(self) -> None:
        scope = Scope.of_table(STUDENTS, "a").with_table(STUDENTS, "b")
        self.assertEqual(scope.resolve_column("b", "Name"), 4)
        with self.assertRaisesRegex(DatabaseError, "Ambiguous column name 'Name'"):
            scope.resolve_column(None, "Name")


class TestExpandStar(unittest.TestCase):
    """验证 * 与 表名.* 的展开顺序，以及按下标取列定义。"""

    def setUp(self) -> None:
        self.scope = Scope.of_table(STUDENTS, "s").with_table(CLASSES, "c")

    def test_star_lists_every_column_in_row_order(self) -> None:
        expanded = self.scope.expand_star()
        self.assertEqual(
            [(table.alias, column.name) for table, column in expanded],
            [("s", "Id"), ("s", "Name"), ("s", "ClassId"), ("c", "Id"), ("c", "Title")],
        )

    def test_qualified_star_lists_only_that_table(self) -> None:
        expanded = self.scope.expand_star("C")
        self.assertEqual([column.name for _, column in expanded], ["Id", "Title"])
        self.assertTrue(all(table.alias == "c" for table, _ in expanded))

    def test_qualified_star_with_unknown_table(self) -> None:
        with self.assertRaisesRegex(DatabaseError, "Unknown table 'x'"):
            self.scope.expand_star("x")

    def test_column_at_returns_the_column_definition(self) -> None:
        self.assertEqual(self.scope.column_at(0).name, "Id")
        self.assertEqual(self.scope.column_at(4).name, "Title")


class TestTableSchemaResolveColumn(unittest.TestCase):
    """验证 TableSchema.resolve_column，单表的 UPDATE 和 DELETE 靠它解析列引用。"""

    def test_resolves_with_and_without_table_name(self) -> None:
        self.assertEqual(STUDENTS.resolve_column(None, "name"), 1)
        self.assertEqual(STUDENTS.resolve_column("", "name"), 1)
        self.assertEqual(STUDENTS.resolve_column("STUDENTS", "Name"), 1)

    def test_other_table_name_is_an_unknown_table(self) -> None:
        with self.assertRaisesRegex(DatabaseError, "Unknown table 'other'"):
            STUDENTS.resolve_column("other", "Name")

    def test_unknown_column(self) -> None:
        with self.assertRaises(DatabaseError):
            STUDENTS.resolve_column(None, "Missing")


class TestCompileExpressionWithResolvers(unittest.TestCase):
    """验证表达式编译器既能用 TableSchema 也能用 Scope 解析列引用。"""

    def compile_sql(self, text: str, resolver: ColumnResolver) -> Evaluator:
        return compile_expression(sqlglot.parse_one(text, read="sqlite"), resolver)

    def test_scope_resolves_columns_in_a_joined_row(self) -> None:
        scope = Scope.of_table(STUDENTS, "s").with_table(CLASSES, "c")
        joined_row = (1, "Ann", 7, 10, "Math")
        self.assertEqual(self.compile_sql("c.Id + s.Id", scope)(joined_row), 11)
        self.assertEqual(self.compile_sql("Title", scope)(joined_row), "Math")

    def test_scope_errors_surface_while_compiling(self) -> None:
        scope = Scope.of_table(STUDENTS, "s")
        for text, message in [
            ("Students.Id", "Unknown table"),
            ("Missing", "Unknown column"),
        ]:
            with self.subTest(sql=text):
                with self.assertRaisesRegex(DatabaseError, message):
                    self.compile_sql(text, scope)

    def test_table_schema_still_works_as_a_resolver(self) -> None:
        evaluator = self.compile_sql("students.name", STUDENTS)
        self.assertEqual(evaluator((1, "Ann", 7)), "Ann")
        with self.assertRaisesRegex(DatabaseError, "Unknown table 'other'"):
            self.compile_sql("other.name", STUDENTS)

    def test_database_prefix_is_still_rejected(self) -> None:
        with self.assertRaises(DatabaseError):
            self.compile_sql("main.students.name", STUDENTS)


if __name__ == "__main__":
    unittest.main()
