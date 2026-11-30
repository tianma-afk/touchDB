"""Tests for Day 4 Part 2: UPDATE, DELETE, arithmetic, LIKE, IN, and BETWEEN."""

import tempfile
import unittest
from unittest.mock import patch

import sqlglot

from touchdb import Database, DatabaseError
from touchdb.catalog import Column, DataType, TableSchema
from touchdb.planner import (
    BoundDelete,
    BoundUpdate,
    bind_delete,
    bind_update,
    extract_table_name,
)


class TestDMLAndExpressions(unittest.TestCase):
    """验证 UPDATE、DELETE 及算术、LIKE、IN、BETWEEN 表达式求值与边界行为。"""

    def _create_students_db(self, tmp_dir: str) -> Database:
        db = Database(tmp_dir)
        db.execute(
            "CREATE TABLE Students ("
            "Id INTEGER NOT NULL, Name TEXT, Score REAL, Active BOOLEAN);"
        )
        db.execute(
            "INSERT INTO Students VALUES "
            "(1, '小明', 80.0, TRUE), "
            "(2, '小红', 90.5, TRUE), "
            "(3, '小李', NULL, FALSE), "
            "(4, 'Alice', 60.0, NULL);"
        )
        return db

    def test_update_workflow_persistence_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = self._create_students_db(tmp_dir)
            try:
                # 1. 带 WHERE 的表达式自增（含 REAL 列接收 int/float 与 NULL 算术传播）
                inc_res = db.execute(
                    "UPDATE students SET score = score + 5 WHERE id <= 3;"
                )
                self.assertEqual(inc_res.affected_rows, 3)
                self.assertIn("Updated 3 row(s)", inc_res.message)
                self.assertEqual(
                    db.execute("SELECT id, score FROM students;").rows,
                    [(1, 85.0), (2, 95.5), (3, None), (4, 60.0)],
                )

                # 2. 值未变化但命中 WHERE 的行仍计入 affected_rows；未命中则返回 0
                same_res = db.execute(
                    "UPDATE students SET Name = '小明' WHERE Id = 1;"
                )
                self.assertEqual(same_res.affected_rows, 1)
                miss_res = db.execute(
                    "UPDATE students SET Score = 100 WHERE Score > 999;"
                )
                self.assertEqual(miss_res.affected_rows, 0)

                # 3. 同一 UPDATE 中多个赋值均读取更新前原始行值
                db.execute("CREATE TABLE pair (a INTEGER NOT NULL, b INTEGER NOT NULL);")
                db.execute("INSERT INTO pair VALUES (10, 20);")
                db.execute("UPDATE pair SET a = b, b = a;")
                self.assertEqual(db.execute("SELECT a, b FROM pair;").rows, [(20, 10)])

                # 4. 全表更新（不带 WHERE）
                all_res = db.execute("UPDATE Students SET Active = FALSE;")
                self.assertEqual(all_res.affected_rows, 4)
                self.assertEqual(
                    db.execute("SELECT Id, Active FROM Students;").rows,
                    [(1, False), (2, False), (3, False), (4, False)],
                )

                # 5. 约束失败（前几行合法但后续行 NOT NULL / 类型错误 / 除零）必须整批回滚
                before_rows = list(db.execute("SELECT * FROM Students;").rows)
                for bad_update in [
                    # 第 4 行 Id=4 时试图置 NULL（如果前 3 行先改 Name='changed'，也必须全部回滚）
                    "UPDATE Students SET Name = 'changed', Id = NULL WHERE Id >= 3;",
                    # INTEGER 列被表达式算出 float（5 / 2 = 2.5）
                    "UPDATE Students SET Id = Id / 2 WHERE Id = 1;",
                    # INTEGER 列赋布尔值
                    "UPDATE Students SET Id = TRUE WHERE Id = 1;",
                    # TEXT 列赋数值
                    "UPDATE Students SET Name = 123 WHERE Id = 1;",
                    # 表达式运行时除零
                    "UPDATE Students SET Score = Score / (Id - 2);",
                ]:
                    with self.subTest(sql=bad_update):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_update)
                        self.assertEqual(
                            db.execute("SELECT * FROM Students;").rows,
                            before_rows,
                        )

                # 6. 刷盘异常时，内存与缓冲池行状态也必须完整回滚，不污染落盘文件
                with patch.object(
                    db.storage.get_heap("Students"),
                    "flush",
                    side_effect=OSError("disk full"),
                ):
                    with self.assertRaises(OSError):
                        db.execute("UPDATE Students SET Name = 'broken';")
                self.assertEqual(
                    db.execute("SELECT * FROM Students;").rows,
                    before_rows,
                )
            finally:
                db.close()

            # 7. 重启实例确认更新持久化且回滚失败的数据未污染文件
            reopened = Database(tmp_dir)
            try:
                self.assertEqual(
                    reopened.execute("SELECT * FROM Students;").rows,
                    [
                        (1, "小明", 85.0, False),
                        (2, "小红", 95.5, False),
                        (3, "小李", None, False),
                        (4, "Alice", 60.0, False),
                    ],
                )
            finally:
                reopened.close()

    def test_delete_workflow_persistence_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = self._create_students_db(tmp_dir)
            try:
                # 1. 条件删除应遵守三值逻辑：Score = NULL 的行不被 Score < 90 删除
                del_res = db.execute("DELETE FROM students WHERE score < 90;")
                self.assertEqual(del_res.affected_rows, 2)
                self.assertIn("Deleted 2 row(s)", del_res.message)
                self.assertEqual(
                    db.execute("SELECT Id, Name FROM Students;").rows,
                    [(2, "小红"), (3, "小李")],
                )

                # 2. 未命中任何行返回 0
                miss_del = db.execute("DELETE FROM Students WHERE Id = 999;")
                self.assertEqual(miss_del.affected_rows, 0)

                # 3. WHERE 表达式求值出错时不删除任何行；刷盘失败时回滚已删除记录
                with self.assertRaises(DatabaseError):
                    db.execute("DELETE FROM Students WHERE 1 / (Id - 2) = 1;")
                self.assertEqual(
                    db.execute("SELECT Id FROM Students;").rows,
                    [(2,), (3,)],
                )

                with patch.object(
                    db.storage.get_heap("Students"),
                    "flush",
                    side_effect=OSError("io error"),
                ):
                    with self.assertRaises(OSError):
                        db.execute("DELETE FROM Students;")
                self.assertEqual(
                    db.execute("SELECT Id FROM Students;").rows,
                    [(2,), (3,)],
                )
            finally:
                db.close()

            # 重启验证条件删除已落盘
            reopened = Database(tmp_dir)
            try:
                self.assertEqual(
                    reopened.execute("SELECT Id, Name FROM Students;").rows,
                    [(2, "小红"), (3, "小李")],
                )
                # 4. 全表删除（无 WHERE）
                clear_res = reopened.execute("DELETE FROM Students;")
                self.assertEqual(clear_res.affected_rows, 2)
                self.assertEqual(reopened.execute("SELECT * FROM Students;").rows, [])
            finally:
                reopened.close()

            # 再次重启验证全表删除持久化
            reopened_again = Database(tmp_dir)
            try:
                self.assertEqual(
                    reopened_again.execute("SELECT * FROM Students;").rows, []
                )
            finally:
                reopened_again.close()

    def test_binder_validation_for_update_and_delete(self) -> None:
        schema = TableSchema(
            name="Students",
            columns=(
                Column("Id", DataType.INTEGER, nullable=False),
                Column("Name", DataType.TEXT),
                Column("Score", DataType.REAL),
            ),
        )

        upd_ast = sqlglot.parse_one(
            "UPDATE Students SET Score = Score + 10, Name = 'ok' WHERE Id = 1",
            read="sqlite",
        )
        self.assertEqual(extract_table_name(upd_ast), "Students")
        bound_upd = bind_update(upd_ast, schema)
        self.assertIsInstance(bound_upd, BoundUpdate)
        self.assertEqual(bound_upd.table_name, "Students")
        self.assertEqual([idx for idx, _ in bound_upd.assignments], [2, 1])
        self.assertIsNotNone(bound_upd.where)

        del_ast = sqlglot.parse_one("DELETE FROM Students WHERE Id = 1", read="sqlite")
        self.assertEqual(extract_table_name(del_ast), "Students")
        bound_del = bind_delete(del_ast, schema)
        self.assertIsInstance(bound_del, BoundDelete)
        self.assertEqual(bound_del.table_name, "Students")
        self.assertIsNotNone(bound_del.where)

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = self._create_students_db(tmp_dir)
            try:
                for bad_dml in [
                    "UPDATE missing_tbl SET Id = 1;",
                    "DELETE FROM missing_tbl;",
                    "UPDATE Students SET UnknownCol = 1;",
                    "UPDATE Students SET Id = 1, id = 2;",
                    "UPDATE Students SET Score = MissingCol + 1;",
                    "UPDATE Students SET Score = Other.Score;",
                    "UPDATE Students SET Score = 1 WHERE MissingCol = 1;",
                    "UPDATE Students AS s SET Score = 1;",
                    "UPDATE Students SET Score = 1 LIMIT 1;",
                    "UPDATE Students SET Score = 1 RETURNING *;",
                    "UPDATE Students SET Score = (SELECT 1);",
                    "DELETE FROM Students AS s WHERE s.Id = 1;",
                    "DELETE FROM Students WHERE MissingCol = 1;",
                    "DELETE FROM Students LIMIT 1;",
                    "DELETE FROM Students RETURNING *;",
                ]:
                    with self.subTest(sql=bad_dml):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_dml)
            finally:
                db.close()

    def test_arithmetic_expressions_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(tmp_dir)
            try:
                db.execute(
                    "CREATE TABLE nums ("
                    "id INTEGER NOT NULL, a INTEGER, b REAL, flag BOOLEAN, label TEXT);"
                )
                db.execute(
                    "INSERT INTO nums VALUES "
                    "(1, 10, 4.0, TRUE, 'hi'), "
                    "(2, NULL, 2.0, FALSE, 'ok'), "
                    "(3, 7, 0.0, TRUE, 'zero');"
                )

                res = db.execute(
                    "SELECT id, a + 2, a - b, a * 3, a / 4, a % 3, (a + 2) * b "
                    "FROM nums WHERE id <= 2;"
                )
                self.assertEqual(
                    res.rows,
                    [
                        (1, 12, 6.0, 30, 2.5, 1, 48.0),
                        (2, None, None, None, None, None, None),
                    ],
                )

                # NULL 参与除/模零运算应按 SQL 语义返回 NULL
                null_div = db.execute("SELECT a / 0, a % 0 FROM nums WHERE id = 2;")
                self.assertEqual(null_div.rows, [(None, None)])

                # 除以 0 与对 0 取模抛出 DatabaseError("除数不能为零")，而非 ZeroDivisionError
                for zero_sql in [
                    "SELECT a / 0 FROM nums WHERE id = 1;",
                    "SELECT a / b FROM nums WHERE id = 3;",
                    "SELECT a % 0 FROM nums WHERE id = 1;",
                    "SELECT a % b FROM nums WHERE id = 3;",
                ]:
                    with self.subTest(sql=zero_sql):
                        with self.assertRaises(DatabaseError) as ctx:
                            db.execute(zero_sql)
                        self.assertIn("除数不能为零", str(ctx.exception))

                # 显式拦截 bool 与非数值类型参与算术运算
                for bad_arith in [
                    "SELECT flag + 1 FROM nums WHERE id = 1;",
                    "SELECT 2 * flag FROM nums WHERE id = 1;",
                    "SELECT label + 1 FROM nums WHERE id = 1;",
                    "SELECT label * 3 FROM nums WHERE id = 1;",
                ]:
                    with self.subTest(sql=bad_arith):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_arith)
            finally:
                db.close()

    def test_like_and_not_like(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(tmp_dir)
            try:
                db.execute(
                    "CREATE TABLE words (id INTEGER NOT NULL, word TEXT, num INTEGER);"
                )
                db.execute(
                    "INSERT INTO words VALUES "
                    "(1, '小明', 10), "
                    "(2, '小红', 20), "
                    "(3, 'a.b', 30), "
                    "(4, 'axb', 40), "
                    "(5, 'line1\nline2', 50), "
                    "(6, '100%_test', 60), "
                    "(7, NULL, 70), "
                    "(8, 'Admin', 80);"
                )

                # % 前缀与 _ 单字符匹配
                self.assertEqual(
                    db.execute("SELECT id FROM words WHERE word LIKE '小%';").rows,
                    [(1,), (2,)],
                )
                self.assertEqual(
                    db.execute("SELECT id FROM words WHERE word LIKE '小_';").rows,
                    [(1,), (2,)],
                )

                # 正则元字符 '.' 必须转义，不可误匹配 'axb'
                self.assertEqual(
                    db.execute("SELECT id FROM words WHERE word LIKE 'a.b';").rows,
                    [(3,)],
                )

                # re.DOTALL 支持跨换行匹配
                self.assertEqual(
                    db.execute("SELECT id FROM words WHERE word LIKE 'line1%2';").rows,
                    [(5,)],
                )

                # ESCAPE 转义通配符
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM words WHERE word LIKE '100!%!_test' ESCAPE '!';"
                    ).rows,
                    [(6,)],
                )

                # 大小写区分
                self.assertEqual(
                    db.execute("SELECT id FROM words WHERE word LIKE 'admin';").rows,
                    [],
                )

                # NOT LIKE 及 NULL 语义（id=7 的 NULL 不应被 NOT LIKE 放行）
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM words WHERE word NOT LIKE '小%' AND id <= 7;"
                    ).rows,
                    [(3,), (4,), (5,), (6,)],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT word LIKE '%', word NOT LIKE '%', 'abc' LIKE NULL "
                        "FROM words WHERE id = 7;"
                    ).rows,
                    [(None, None, None)],
                )

                # 非字符串参与或非法 ESCAPE 报错
                for bad_like in [
                    "SELECT num LIKE '1%' FROM words WHERE id = 1;",
                    "SELECT word LIKE 123 FROM words WHERE id = 1;",
                    "SELECT word LIKE 'a!' ESCAPE '!' FROM words WHERE id = 1;",
                    "SELECT word LIKE 'a' ESCAPE '!!' FROM words WHERE id = 1;",
                ]:
                    with self.subTest(sql=bad_like):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_like)
            finally:
                db.close()

    def test_in_not_in_and_between(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(tmp_dir)
            try:
                db.execute(
                    "CREATE TABLE scores ("
                    "id INTEGER NOT NULL, val INTEGER, tag TEXT, active BOOLEAN);"
                )
                db.execute(
                    "INSERT INTO scores VALUES "
                    "(1, 60, 'a', TRUE), "
                    "(2, 75, 'b', FALSE), "
                    "(3, 90, 'c', TRUE), "
                    "(4, 95, 'd', FALSE), "
                    "(5, NULL, NULL, NULL);"
                )

                # IN / NOT IN 常规匹配与三值逻辑（含列表存在 NULL）
                self.assertEqual(
                    db.execute(
                        "SELECT id, val IN (60, 90, NULL), val NOT IN (60, 90, NULL) "
                        "FROM scores;"
                    ).rows,
                    [
                        (1, True, False),
                        (2, None, None),
                        (3, True, False),
                        (4, None, None),
                        (5, None, None),
                    ],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM scores WHERE val NOT IN (60, 90);"
                    ).rows,
                    [(2,), (4,)],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM scores WHERE val IN (50 + 10, id * 30);"
                    ).rows,
                    [(1,), (3,)],
                )

                # bool 与 int 禁止在 IN 中隐式相等
                for bad_in in [
                    "SELECT val IN (60, TRUE) FROM scores WHERE id = 1;",
                    "SELECT active IN (1, 0) FROM scores WHERE id = 1;",
                    "SELECT id IN (SELECT id FROM scores) FROM scores;",
                ]:
                    with self.subTest(sql=bad_in):
                        with self.assertRaises(DatabaseError):
                            db.execute(bad_in)

                # BETWEEN / NOT BETWEEN 闭区间与三值逻辑
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM scores WHERE val BETWEEN 60 AND 90;"
                    ).rows,
                    [(1,), (2,), (3,)],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM scores WHERE val NOT BETWEEN 60 AND 90;"
                    ).rows,
                    [(4,)],
                )
                # 50 BETWEEN 60 AND NULL -> False (NOT -> True); 75 BETWEEN 60 AND NULL -> None
                self.assertEqual(
                    db.execute(
                        "SELECT id, "
                        "val BETWEEN 70 AND NULL, "
                        "val NOT BETWEEN 70 AND NULL, "
                        "val BETWEEN NULL AND 70, "
                        "val NOT BETWEEN NULL AND 70 "
                        "FROM scores WHERE id IN (1, 2, 5);"
                    ).rows,
                    [
                        (1, False, True, None, None),
                        (2, None, None, False, True),
                        (5, None, None, None, None),
                    ],
                )

                with self.assertRaises(DatabaseError):
                    db.execute("SELECT tag BETWEEN 1 AND 10 FROM scores WHERE id = 1;")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
