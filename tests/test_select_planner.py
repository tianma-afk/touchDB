"""SELECT 规划的测试：表别名、限定列、表名.*，以及绑定阶段的各种报错。"""

import tempfile
import unittest

from touchdb import Database, DatabaseError
from touchdb.catalog import Column, DataType, TableSchema
from touchdb.execution import Filter, Project, Scan
from touchdb.parser import parse_sql
from touchdb.planner import BoundSelect, SelectPlan, bind_select, build_select_plan

STUDENT_COLUMNS = ("Id", "Name", "Age")
STUDENT_ROWS = [(1, "Ann", 20), (2, "Bob", 17), (3, "Cid", None), (4, "Dee", 25)]


class TestSelectWithAlias(unittest.TestCase):
    """通过 Database 验证表别名、限定列和 表名.* 的查询结果与报错。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.database = Database(temp_dir.name)
        self.addCleanup(self.database.close)
        self.database.execute(
            "CREATE TABLE Students (Id INTEGER NOT NULL, Name TEXT, Age INTEGER);"
        )
        self.database.execute(
            "INSERT INTO Students VALUES "
            "(1, 'Ann', 20), (2, 'Bob', 17), (3, 'Cid', NULL), (4, 'Dee', 25);"
        )

    def assert_select_fails(self, sql: str, message: str) -> None:
        with self.assertRaisesRegex(DatabaseError, message):
            self.database.execute(sql)

    def test_alias_in_select_list_and_where(self) -> None:
        result = self.database.execute("SELECT s.id FROM students s WHERE s.age > 18;")
        self.assertEqual(result.columns, ("Id",))
        self.assertEqual(result.rows, [(1,), (4,)])

    def test_as_keyword_and_alias_ignores_case(self) -> None:
        result = self.database.execute(
            "SELECT S.ID, s.name AS who FROM Students AS S WHERE S.Age >= 17;"
        )
        self.assertEqual(result.columns, ("Id", "who"))
        self.assertEqual(result.rows, [(1, "Ann"), (2, "Bob"), (4, "Dee")])

    def test_quoted_alias_with_space(self) -> None:
        result = self.database.execute(
            'SELECT "my t".name FROM students "my t" WHERE "my t".id = 2;'
        )
        self.assertEqual(result.rows, [("Bob",)])

    def test_table_name_is_the_qualifier_when_there_is_no_alias(self) -> None:
        result = self.database.execute(
            "SELECT STUDENTS.name FROM students WHERE students.id = 1;"
        )
        self.assertEqual(result.columns, ("Name",))
        self.assertEqual(result.rows, [("Ann",)])

    def test_qualified_star(self) -> None:
        for sql in [
            "SELECT s.* FROM students s;",
            "SELECT S.* FROM students s;",
            "SELECT students.* FROM students;",
        ]:
            with self.subTest(sql=sql):
                result = self.database.execute(sql)
                self.assertEqual(result.columns, STUDENT_COLUMNS)
                self.assertEqual(result.rows, STUDENT_ROWS)

    def test_qualified_star_mixed_with_other_items(self) -> None:
        result = self.database.execute(
            "SELECT s.name, s.*, s.id + 1 AS next_id FROM students s WHERE s.id = 1;"
        )
        self.assertEqual(result.columns, ("Name", "Id", "Name", "Age", "next_id"))
        self.assertEqual(result.rows, [("Ann", 1, "Ann", 20, 2)])

    def test_plain_star_is_unchanged(self) -> None:
        for sql in ["SELECT * FROM students;", "SELECT * FROM students s;"]:
            with self.subTest(sql=sql):
                result = self.database.execute(sql)
                self.assertEqual(result.columns, STUDENT_COLUMNS)
                self.assertEqual(result.rows, STUDENT_ROWS)

    def test_output_column_names(self) -> None:
        result = self.database.execute(
            "SELECT s.id, s.name AS who, s.age + 1, 5 FROM students s WHERE s.id = 1;"
        )
        self.assertEqual(result.columns, ("Id", "who", "s.age + 1", "5"))
        self.assertEqual(result.rows, [(1, "Ann", 21, 5)])

    def test_alias_hides_real_table_name(self) -> None:
        for sql in [
            "SELECT students.id FROM students s;",
            "SELECT s.id FROM students s WHERE students.id = 1;",
            "SELECT students.* FROM students s;",
        ]:
            with self.subTest(sql=sql):
                self.assert_select_fails(sql, "未知表名 'students'")

    def test_unknown_table_and_column_messages(self) -> None:
        for sql, message in [
            ("SELECT other.id FROM students s;", "未知表名 'other'"),
            ("SELECT other.* FROM students s;", "未知表名 'other'"),
            ("SELECT missing FROM students s;", "未知列名 'missing'"),
            ("SELECT s.missing FROM students s;", "未知列名 's.missing'"),
            ("SELECT s.id FROM students s WHERE gone = 1;", "未知列名 'gone'"),
        ]:
            with self.subTest(sql=sql):
                self.assert_select_fails(sql, message)

    def test_bad_references_are_reported_even_when_the_table_is_empty(self) -> None:
        self.database.execute("CREATE TABLE empty_table (value INTEGER);")
        for sql, message in [
            ("SELECT e.missing FROM empty_table e;", "未知列名"),
            ("SELECT x.value FROM empty_table e;", "未知表名"),
            ("SELECT ABS(e.value) FROM empty_table e;", "ABS"),
        ]:
            with self.subTest(sql=sql):
                self.assert_select_fails(sql, message)

    def test_unsupported_select_syntax_is_rejected(self) -> None:
        for sql in [
            "SELECT s.* AS everything FROM students s;",
            "SELECT * AS everything FROM students;",
            "SELECT * FROM students AS s(a, b, c);",
            'SELECT * FROM students AS "";',
            "SELECT * FROM main.students;",
            "SELECT main.students.id FROM students;",
            "SELECT * FROM (SELECT 1) AS t;",
            "SELECT 1;",
        ]:
            with self.subTest(sql=sql):
                with self.assertRaises(DatabaseError):
                    self.database.execute(sql)

    def test_clauses_not_supported_yet_are_rejected(self) -> None:
        for sql in [
            "SELECT id FROM students ORDER BY id;",
            "SELECT id FROM students LIMIT 1;",
            "SELECT id FROM students OFFSET 1;",
            "SELECT DISTINCT id FROM students;",
            "SELECT age FROM students GROUP BY age;",
            "SELECT age FROM students HAVING age > 10;",
            "WITH cte AS (SELECT id FROM students) SELECT id FROM cte;",
            "SELECT s.id FROM students s RIGHT JOIN students t ON s.id = t.id;",
            "SELECT s.id FROM students s NATURAL JOIN students t;",
            "SELECT s.id FROM students s JOIN students t USING (id);",
        ]:
            with self.subTest(sql=sql):
                with self.assertRaises(DatabaseError):
                    self.database.execute(sql)

    def test_plan_is_scan_then_filter_then_project(self) -> None:
        statement = parse_sql("SELECT s.name FROM students s WHERE s.age > 18;")
        plan = build_select_plan(statement, self.database.storage)
        self.assertIsInstance(plan, SelectPlan)
        self.assertEqual(plan.column_names, ("Name",))
        self.assertIsInstance(plan.root, Project)
        self.assertIsInstance(plan.root.source, Filter)
        self.assertIsInstance(plan.root.source.source, Scan)
        self.assertEqual(list(plan.root), [("Ann",), ("Dee",)])

    def test_plan_without_where_has_no_filter(self) -> None:
        statement = parse_sql("SELECT name FROM students;")
        plan = build_select_plan(statement, self.database.storage)
        self.assertIsInstance(plan.root, Project)
        self.assertIsInstance(plan.root.source, Scan)
        self.assertEqual(len(list(plan.root)), 4)


class TestBindSelect(unittest.TestCase):
    """直接验证 bind_select：它只需要一个按表名取表结构的函数，不依赖存储层。"""

    schema = TableSchema(
        name="Students",
        columns=(
            Column("Id", DataType.INTEGER, nullable=False),
            Column("Name", DataType.TEXT),
            Column("Age", DataType.INTEGER),
        ),
    )

    def lookup_schema(self, table_name: str) -> TableSchema:
        if table_name.lower() != "students":
            raise DatabaseError(f"表 '{table_name}' 不存在")
        return self.schema

    def bind(self, sql: str) -> BoundSelect:
        return bind_select(parse_sql(sql), self.lookup_schema)

    def test_binds_scope_items_and_where(self) -> None:
        bound = self.bind("SELECT s.id, name AS who FROM STUDENTS s WHERE s.age > 18;")
        self.assertEqual(bound.scope.tables[0].alias, "s")
        self.assertIs(bound.scope.tables[0].schema, self.schema)
        self.assertEqual([item.name for item in bound.items], ["Id", "who"])
        self.assertEqual(bound.where.sql(), "s.age > 18")

    def test_alias_defaults_to_the_table_name_from_the_schema(self) -> None:
        bound = self.bind("SELECT id FROM STUDENTS;")
        self.assertEqual(bound.scope.tables[0].alias, "Students")
        self.assertIsNone(bound.where)

    def test_star_expands_to_qualified_columns(self) -> None:
        bound = self.bind("SELECT * FROM students s;")
        self.assertEqual(
            [item.expression.sql() for item in bound.items], ["s.Id", "s.Name", "s.Age"]
        )
        self.assertEqual([item.name for item in bound.items], list(STUDENT_COLUMNS))

    def test_lookup_errors_are_passed_through(self) -> None:
        with self.assertRaisesRegex(DatabaseError, "表 'ghost' 不存在"):
            self.bind("SELECT * FROM ghost;")

    def test_unresolvable_columns_are_rejected_by_the_binder_itself(self) -> None:
        for sql, message in [
            ("SELECT missing + 1 FROM students;", "未知列名 'missing'"),
            ("SELECT missing AS who FROM students;", "未知列名 'missing'"),
            ("SELECT id FROM students WHERE gone > 1;", "未知列名 'gone'"),
            ("SELECT id FROM students s WHERE students.id = 1;", "未知表名"),
            ("SELECT main.students.id + 1 FROM students;", "不支持的 SQL 子句或选项"),
        ]:
            with self.subTest(sql=sql):
                with self.assertRaisesRegex(DatabaseError, message):
                    self.bind(sql)


if __name__ == "__main__":
    unittest.main()
