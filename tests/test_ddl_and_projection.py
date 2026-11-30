"""Tests for Day 4 Part 1: DDL extensions, introspection, and alias/expression projection."""

from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest

from touchdb import Database, DatabaseError
from touchdb.__main__ import main
from touchdb.execution import Project, Scan


class TestDDLAndProjection(unittest.TestCase):
    """验证 DDL 扩展、表结构查看与列别名/表达式投影能力。"""

    def test_create_if_not_exists_and_drop_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir)
            db = Database(data_path)
            try:
                created = db.execute(
                    "CREATE TABLE IF NOT EXISTS Students (Id INTEGER NOT NULL, Name TEXT);"
                )
                self.assertIn("Students", created.message)
                self.assertTrue((data_path / "Students.tdb").exists())
                self.assertTrue((data_path / "catalog.json").exists())

                db.execute("INSERT INTO Students VALUES (1, 'Alice');")

                # 已存在且大小写不同时，IF NOT EXISTS 应跳过并不破坏已有数据
                skipped = db.execute(
                    "CREATE TABLE IF NOT EXISTS students (id INTEGER);"
                )
                self.assertIn("Students", skipped.message)
                existing_rows = db.execute("SELECT * FROM Students;")
                self.assertEqual(existing_rows.rows, [(1, "Alice")])

                # 未带 IF NOT EXISTS 时重复建表仍报错
                with self.assertRaises(DatabaseError):
                    db.execute("CREATE TABLE students (id INTEGER);")

                # 表已存在时，非法建表选项/类型仍应被校验拒绝
                with self.assertRaises(DatabaseError):
                    db.execute("CREATE TABLE IF NOT EXISTS Students (id BADTYPE);")
                with self.assertRaises(DatabaseError):
                    db.execute("CREATE TEMPORARY TABLE IF NOT EXISTS TempT (id INT);")

                # DROP TABLE 不区分大小写删除内存与磁盘文件
                dropped = db.execute("DROP TABLE students;")
                self.assertIn("students", dropped.message.lower())
                self.assertFalse((data_path / "Students.tdb").exists())
                self.assertFalse(db.storage.has_table("Students"))

                with self.assertRaises(DatabaseError):
                    db.execute("SELECT * FROM Students;")
                with self.assertRaises(DatabaseError):
                    db.execute("DROP TABLE Students;")

                # DROP TABLE IF EXISTS 对不存在的表应正常跳过
                drop_missing = db.execute("DROP TABLE IF EXISTS Students;")
                self.assertIn("Students", drop_missing.message)

                # 删除后可重新建表，DROP TABLE IF EXISTS 对存在的表也可正常删除
                db.execute("CREATE TABLE Students (code TEXT NOT NULL);")
                db.execute("INSERT INTO Students VALUES ('S01');")
                drop_existing = db.execute("DROP TABLE IF EXISTS students;")
                self.assertIn("students", drop_existing.message.lower())
                self.assertFalse((data_path / "Students.tdb").exists())

                # 不支持的 DROP 选项或对象类型
                with self.assertRaises(DatabaseError):
                    db.execute("DROP VIEW Students;")
                with self.assertRaises(DatabaseError):
                    db.execute("DROP TABLE Students CASCADE;")
            finally:
                db.close()

            # 重启实例确认删除已持久化
            reopened = Database(data_path)
            try:
                self.assertEqual(reopened.storage.list_tables(), [])
            finally:
                reopened.close()

    def test_show_tables_and_describe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(tmp_dir)
            try:
                empty_show = db.execute("SHOW TABLES;")
                self.assertEqual(empty_show.columns, ("table_name",))
                self.assertEqual(empty_show.rows, [])

                db.execute("CREATE TABLE zeta (id INT);")
                db.execute(
                    "CREATE TABLE Alpha (Id INTEGER NOT NULL, Name TEXT, Score REAL, Active BOOLEAN);"
                )
                db.execute("CREATE TABLE beta (flag BOOLEAN NOT NULL);")

                show_res = db.execute("show tables;")
                self.assertEqual(show_res.columns, ("table_name",))
                self.assertEqual(
                    show_res.rows,
                    [("Alpha",), ("beta",), ("zeta",)],
                )

                desc_res = db.execute("DESCRIBE alpha;")
                self.assertEqual(desc_res.columns, ("column", "type", "nullable"))
                self.assertEqual(
                    desc_res.rows,
                    [
                        ("Id", "INTEGER", False),
                        ("Name", "TEXT", True),
                        ("Score", "REAL", True),
                        ("Active", "BOOLEAN", True),
                    ],
                )

                short_desc = db.execute("DESC BETA;")
                self.assertEqual(short_desc.columns, ("column", "type", "nullable"))
                self.assertEqual(short_desc.rows, [("flag", "BOOLEAN", False)])

                db.execute("DROP TABLE beta;")
                after_drop = db.execute("SHOW TABLES;")
                self.assertEqual(after_drop.rows, [("Alpha",), ("zeta",)])

                for bad_sql in [
                    "DESCRIBE missing_table;",
                    "DESCRIBE EXTENDED Alpha;",
                    "DESCRIBE db.Alpha;",
                    "SHOW DATABASES;",
                    "SHOW COLUMNS FROM Alpha;",
                    "EXPLAIN SELECT 1;",
                ]:
                    with self.subTest(sql=bad_sql):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_sql)
            finally:
                db.close()

            # 验证 CLI 下执行 SHOW TABLES 与 DESCRIBE 无多余 stderr 警告
            for sql, expected_text in [
                ("SHOW TABLES;", "Alpha"),
                ("DESCRIBE Alpha;", "INTEGER"),
            ]:
                stdout = io.StringIO()
                stderr = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = main(["--data-dir", tmp_dir, "-e", sql])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")
                self.assertIn(expected_text, stdout.getvalue())

    def test_select_alias_and_expression_projection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(tmp_dir)
            try:
                db.execute(
                    "CREATE TABLE Students (Id INTEGER NOT NULL, Name TEXT, Score REAL, Active BOOLEAN);"
                )
                db.execute(
                    "INSERT INTO Students VALUES "
                    "(1, 'Alice', 95.0, TRUE), "
                    "(2, 'Bob', 82.5, FALSE), "
                    "(3, 'Carol', NULL, TRUE);"
                )

                # 列别名、规范列名保留与表限定列引用混合投影
                alias_res = db.execute(
                    "SELECT id, students.name AS StudentName, score AS final_score "
                    "FROM students WHERE id <= 2;"
                )
                self.assertEqual(
                    alias_res.columns,
                    ("Id", "StudentName", "final_score"),
                )
                self.assertEqual(
                    alias_res.rows,
                    [(1, "Alice", 95.0), (2, "Bob", 82.5)],
                )

                # * 与别名列混合投影
                star_mix = db.execute(
                    "SELECT *, id AS CopyId FROM Students WHERE Id = 1;"
                )
                self.assertEqual(
                    star_mix.columns,
                    ("Id", "Name", "Score", "Active", "CopyId"),
                )
                self.assertEqual(star_mix.rows, [(1, "Alice", 95.0, True, 1)])

                # 字面量、取负、比较、三值逻辑与空值判断投影（含带别名与不带别名）
                expr_res = db.execute(
                    "SELECT Name, -Score AS neg_score, Score >= 90 AS passed, "
                    "100, NOT Active, Score IS NULL, Active AND Score >= 90 AS honor "
                    "FROM Students;"
                )
                self.assertEqual(
                    expr_res.columns,
                    (
                        "Name",
                        "neg_score",
                        "passed",
                        "100",
                        "NOT Active",
                        "Score IS NULL",
                        "honor",
                    ),
                )
                self.assertEqual(
                    expr_res.rows,
                    [
                        ("Alice", -95.0, True, 100, False, False, True),
                        ("Bob", -82.5, False, 100, True, False, False),
                        ("Carol", None, None, 100, False, True, None),
                    ],
                )

                # 空表上遇到尚不支持的函数/聚合表达式也应立即报错
                db.execute("CREATE TABLE empty_tbl (val INTEGER);")
                for bad_select in [
                    "SELECT ABS(val) FROM empty_tbl;",
                    "SELECT COUNT(*) FROM Students;",
                    "SELECT * AS all_cols FROM Students;",
                    'SELECT Id AS "" FROM Students;',
                    "SELECT missing AS m FROM Students;",
                    "SELECT other.Id AS oid FROM Students;",
                ]:
                    with self.subTest(sql=bad_select):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_select)
            finally:
                db.close()

    def test_project_operator_with_evaluators(self) -> None:
        rows = [(1, 10), (2, 20)]
        projected = Project(
            source=Scan(rows),
            evaluators=(
                lambda row: row[0],
                lambda row: -row[1],
                lambda row: row[1] > 15,
            ),
        )
        self.assertEqual(list(projected), [(1, -10, False), (2, -20, True)])


if __name__ == "__main__":
    unittest.main()
