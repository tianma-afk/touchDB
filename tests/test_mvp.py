"""End-to-end MVP tests for TouchDB."""

from contextlib import redirect_stderr, redirect_stdout
import io
import tempfile
import unittest
from unittest.mock import patch

from touchdb import Database, DatabaseError, QueryResult
from touchdb.__main__ import format_result, main


class TestDatabaseMVP(unittest.TestCase):
    """验证 README 流程、持久化、类型约束、三值逻辑与 CLI 入口。"""

    def test_readme_workflow_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(tmp_dir)
            try:
                create_res = db.execute(
                    "CREATE TABLE students (id INTEGER NOT NULL, name TEXT, score REAL);"
                )
                self.assertIsInstance(create_res, QueryResult)
                self.assertIn("students", create_res.message)

                insert_res = db.execute(
                    "INSERT INTO students VALUES (1, '小明', 85.5), (2, '小红', 92);"
                )
                self.assertEqual(insert_res.affected_rows, 2)

                all_res = db.execute("SELECT * FROM students;")
                self.assertEqual(all_res.columns, ("id", "name", "score"))
                self.assertEqual(
                    all_res.rows,
                    [(1, "小明", 85.5), (2, "小红", 92)],
                )

                high_res = db.execute(
                    "SELECT name, score FROM students WHERE score >= 90;"
                )
                self.assertEqual(high_res.columns, ("name", "score"))
                self.assertEqual(high_res.rows, [("小红", 92)])

                partial_insert = db.execute(
                    "INSERT INTO students (id, name) VALUES (3, '小李');"
                )
                self.assertEqual(partial_insert.affected_rows, 1)

                null_res = db.execute(
                    "SELECT name FROM students WHERE score IS NULL;"
                )
                self.assertEqual(null_res.columns, ("name",))
                self.assertEqual(null_res.rows, [("小李",)])
            finally:
                db.close()

            # 重启数据库实例后，确认落盘数据完整恢复
            reopened = Database(tmp_dir)
            try:
                persisted = reopened.execute("SELECT * FROM students;")
                self.assertEqual(persisted.columns, ("id", "name", "score"))
                self.assertEqual(
                    persisted.rows,
                    [(1, "小明", 85.5), (2, "小红", 92), (3, "小李", None)],
                )
            finally:
                reopened.close()

    def test_constraints_and_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with Database(tmp_dir) as db:
                db.execute(
                    "CREATE TABLE items (Id INTEGER NOT NULL, Label TEXT, Price REAL, Active BOOLEAN);"
                )

                # NOT NULL 校验（显式 NULL 与缺省列）
                with self.assertRaises(DatabaseError):
                    db.execute("INSERT INTO items VALUES (NULL, 'a', 1.0, TRUE);")
                with self.assertRaises(DatabaseError):
                    db.execute("INSERT INTO items (Label) VALUES ('missing_id');")

                # 类型不匹配校验
                for bad_insert in [
                    "INSERT INTO items VALUES ('one', 'a', 1.0, TRUE);",
                    "INSERT INTO items VALUES (1.5, 'a', 1.0, TRUE);",
                    "INSERT INTO items VALUES (TRUE, 'a', 1.0, TRUE);",
                    "INSERT INTO items VALUES (1, 123, 1.0, TRUE);",
                    "INSERT INTO items VALUES (1, 'a', 'bad', TRUE);",
                    "INSERT INTO items VALUES (1, 'a', 1.0, 1);",
                ]:
                    with self.subTest(sql=bad_insert):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_insert)

                # 重复建表（含大小写不同）
                with self.assertRaises(DatabaseError):
                    db.execute("CREATE TABLE ITEMS (id INTEGER);")

                # 操作不存在的表
                with self.assertRaises(DatabaseError):
                    db.execute("SELECT * FROM ghost;")
                with self.assertRaises(DatabaseError):
                    db.execute("INSERT INTO ghost VALUES (1);")

                # 未支持语句拦截
                with self.assertRaises(DatabaseError):
                    db.execute("ALTER TABLE items ADD COLUMN extra INTEGER;")

                # 大小写不区分，但输出列名保持建表时的规范名称
                db.execute("INSERT INTO ITEMS (id, label, price, active) VALUES (10, 'pen', 3.5, TRUE);")
                case_res = db.execute("SELECT label, id FROM items WHERE ID = 10;")
                self.assertEqual(case_res.columns, ("Label", "Id"))
                self.assertEqual(case_res.rows, [("pen", 10)])

                # 布尔与整数比较拦截（需要有非空行触发运行时比较）
                with self.assertRaises(DatabaseError):
                    db.execute("SELECT * FROM items WHERE Id = TRUE;")
                with self.assertRaises(DatabaseError):
                    db.execute("SELECT * FROM items WHERE Active = 1;")

    def test_three_valued_logic_with_not_and_or(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with Database(tmp_dir) as db:
                db.execute(
                    "CREATE TABLE flags (id INTEGER NOT NULL, flag BOOLEAN, score INTEGER);"
                )
                db.execute(
                    "INSERT INTO flags VALUES "
                    "(1, TRUE, 10), "
                    "(2, FALSE, 10), "
                    "(3, TRUE, NULL), "
                    "(4, FALSE, NULL), "
                    "(5, NULL, 10), "
                    "(6, NULL, NULL);"
                )

                # True AND NULL -> UNKNOWN(过滤)；False AND NULL -> False(过滤)
                and_res = db.execute(
                    "SELECT id FROM flags WHERE flag AND score > 5;"
                )
                self.assertEqual(and_res.rows, [(1,)])

                # NOT (False AND NULL) -> True(保留)；NOT (True AND NULL) -> UNKNOWN(过滤)
                not_and_res = db.execute(
                    "SELECT id FROM flags WHERE NOT (flag AND score > 5);"
                )
                self.assertEqual(not_and_res.rows, [(2,), (4,)])

                # True OR NULL -> True(保留)；False OR NULL -> UNKNOWN(过滤)
                or_res = db.execute(
                    "SELECT id FROM flags WHERE flag OR score > 5;"
                )
                self.assertEqual(or_res.rows, [(1,), (2,), (3,), (5,)])

                # NOT (False OR NULL) -> UNKNOWN(过滤)；NOT (False OR False) -> True
                not_or_res = db.execute(
                    "SELECT id FROM flags WHERE NOT (flag OR score < 5);"
                )
                self.assertEqual(not_or_res.rows, [(2,)])

                # IS NOT NULL 联合逻辑测试
                is_not_null_res = db.execute(
                    "SELECT id FROM flags WHERE flag IS NOT NULL AND score IS NULL;"
                )
                self.assertEqual(is_not_null_res.rows, [(3,), (4,)])

    def test_cli_execute_and_repl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            cases = [
                ("CREATE TABLE users (id INTEGER NOT NULL, name TEXT);", 0),
                ("INSERT INTO users VALUES (1, 'Alice'), (2, NULL);", 0),
                ("SELECT * FROM users;", 0),
                ("SELECT * FROM nonexistent;", 1),
                ("SELECT 1", 1),
                ("NOT VALID SQL", 1),
            ]
            outputs: list[str] = []
            for sql, expected_code in cases:
                stdout = io.StringIO()
                stderr = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = main(["--data-dir", tmp_dir, "-e", sql])
                self.assertEqual(code, expected_code, msg=f"SQL failed: {sql}")
                if expected_code == 0:
                    self.assertEqual(stderr.getvalue(), "")
                    outputs.append(stdout.getvalue())
                else:
                    self.assertNotEqual(stderr.getvalue().strip(), "")

            select_output = outputs[2]
            self.assertIn("id", select_output)
            self.assertIn("name", select_output)
            self.assertIn("Alice", select_output)
            self.assertIn("NULL", select_output)
            self.assertIn("(2 rows)", select_output)

            # 验证 REPL：多行输入、报错不退出、.quit 正常退出
            repl_stdout = io.StringIO()
            repl_stderr = io.StringIO()
            inputs = [
                "SELECT *",
                "FROM users WHERE id = 1;",
                "SELECT * FROM missing;",
                ".quit",
            ]
            with (
                patch("builtins.input", side_effect=inputs),
                redirect_stdout(repl_stdout),
                redirect_stderr(repl_stderr),
            ):
                repl_code = main(["--data-dir", tmp_dir])

            self.assertEqual(repl_code, 0)
            self.assertIn("Alice", repl_stdout.getvalue())
            self.assertIn("(1 row)", repl_stdout.getvalue())
            self.assertIn("Error:", repl_stderr.getvalue())

            # 验证字符串内含分号时的多行续行，以及 .exit / EOFError / KeyboardInterrupt 退出
            with (
                patch(
                    "builtins.input",
                    side_effect=[
                        "INSERT INTO users VALUES (3, 'a;",
                        "b');",
                        ".exit",
                    ],
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(["--data-dir", tmp_dir]), 0)

            for exc in (EOFError, KeyboardInterrupt):
                with (
                    patch("builtins.input", side_effect=exc),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(main(["--data-dir", tmp_dir]), 0)

            with Database(tmp_dir) as check_db:
                check_res = format_result(
                    check_db.execute("SELECT name FROM users WHERE id = 3;")
                )
            self.assertIn("a;\nb", check_res)

            # 空结果集格式化检查
            empty_table = format_result(QueryResult(columns=("id",), rows=[]))
            self.assertIn("id", empty_table)
            self.assertIn("(0 rows)", empty_table)
