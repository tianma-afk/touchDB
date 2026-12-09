"""端到端多表 JOIN 查询测试：INNER/LEFT/CROSS JOIN、自连接、多表连接及异常校验。"""

import tempfile
import unittest

from touchdb import Database, DatabaseError
from touchdb.execution import HashJoin, NestedLoopJoin
from touchdb.parser import parse_sql
from touchdb.planner import build_select_plan


class TestSelectJoins(unittest.TestCase):
    """验证 SELECT 中各类多表 JOIN 的执行计划、结果与错误处理。"""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.db = Database(temp_dir.name)
        self.addCleanup(self.db.close)

        self.db.execute(
            "CREATE TABLE classes (id INTEGER NOT NULL, title TEXT NOT NULL, min_score REAL);"
        )
        self.db.execute(
            "CREATE TABLE students ("
            "id INTEGER NOT NULL, name TEXT NOT NULL, class_id INTEGER, score REAL"
            ");"
        )
        self.db.execute(
            "INSERT INTO classes VALUES "
            "(10, '数据库', 80.0), (20, '操作系统', 75.0), (30, '编译原理', 85.0);"
        )
        self.db.execute(
            "INSERT INTO students VALUES "
            "(1, '小明', 10, 90.0),"
            "(2, '小红', 10, 80.0),"
            "(3, '小李', 20, 70.0),"
            "(4, '小王', 20, NULL),"
            "(5, '小赵', NULL, 88.0);"
        )

    def test_inner_join_uses_hash_join(self) -> None:
        sql = (
            "SELECT s.name, c.title FROM students s "
            "INNER JOIN classes c ON s.class_id = c.id;"
        )
        plan = build_select_plan(parse_sql(sql), self.db.storage)
        self.assertIsInstance(plan.root.source, HashJoin)
        self.assertEqual(
            self.db.execute(sql).rows,
            [
                ("小明", "数据库"),
                ("小红", "数据库"),
                ("小李", "操作系统"),
                ("小王", "操作系统"),
            ],
        )

    def test_left_join_with_extra_on_condition_and_where(self) -> None:
        left_res = self.db.execute(
            "SELECT s.name, c.title FROM students s "
            "LEFT JOIN classes c ON s.class_id = c.id AND s.score >= c.min_score;"
        )
        self.assertEqual(
            left_res.rows,
            [
                ("小明", "数据库"),
                ("小红", "数据库"),
                ("小李", None),
                ("小王", None),
                ("小赵", None),
            ],
        )

        # LEFT JOIN 配合 WHERE 过滤未匹配行
        unmatched = self.db.execute(
            "SELECT s.name FROM students s "
            "LEFT OUTER JOIN classes c ON s.class_id = c.id "
            "WHERE c.id IS NULL;"
        )
        self.assertEqual(unmatched.rows, [("小赵",)])

    def test_non_equi_and_cross_join_use_nested_loop_join(self) -> None:
        non_equi_sql = (
            "SELECT s.name, c.title FROM students s "
            "JOIN classes c ON s.score > c.min_score AND s.class_id = 10;"
        )
        plan = build_select_plan(parse_sql(non_equi_sql), self.db.storage)
        self.assertIsInstance(plan.root.source, NestedLoopJoin)
        self.assertEqual(
            self.db.execute(non_equi_sql).rows,
            [
                ("小明", "数据库"),
                ("小明", "操作系统"),
                ("小明", "编译原理"),
                ("小红", "操作系统"),
            ],
        )

        # CROSS JOIN 与逗号连接
        cross_res = self.db.execute(
            "SELECT s.id, c.id FROM students s CROSS JOIN classes c WHERE s.id = 1;"
        )
        self.assertEqual(cross_res.rows, [(1, 10), (1, 20), (1, 30)])

        comma_res = self.db.execute(
            "SELECT s.name, c.title FROM students s, classes c "
            "WHERE s.class_id = c.id AND s.id <= 2;"
        )
        self.assertEqual(comma_res.rows, [("小明", "数据库"), ("小红", "数据库")])

    def test_self_join_three_table_join_and_qualified_star(self) -> None:
        # 自连接
        self_join = self.db.execute(
            "SELECT a.name, b.name FROM students a JOIN students b "
            "ON a.class_id = b.class_id AND a.id < b.id;"
        )
        self.assertEqual(self_join.rows, [("小明", "小红"), ("小李", "小王")])

        # 三表连接与表名.* 展开
        self.db.execute("CREATE TABLE rooms (class_id INTEGER NOT NULL, room TEXT NOT NULL);")
        self.db.execute("INSERT INTO rooms VALUES (10, 'A101'), (20, 'B202');")
        three_way = self.db.execute(
            "SELECT s.name, c.title, r.room FROM students s "
            "JOIN classes c ON s.class_id = c.id "
            "JOIN rooms r ON c.id = r.class_id "
            "WHERE s.id = 1;"
        )
        self.assertEqual(three_way.rows, [("小明", "数据库", "A101")])

        star_res = self.db.execute(
            "SELECT r.* FROM students s JOIN rooms r ON s.class_id = r.class_id WHERE s.id = 3;"
        )
        self.assertEqual(star_res.columns, ("class_id", "room"))
        self.assertEqual(star_res.rows, [(20, "B202")])

    def test_invalid_joins_and_unsupported_clauses_are_rejected(self) -> None:
        for bad_sql in [
            "SELECT id FROM students s JOIN classes c ON s.class_id = c.id;",
            "SELECT * FROM students s JOIN classes s ON s.class_id = s.id;",
            "SELECT * FROM students s RIGHT JOIN classes c ON s.class_id = c.id;",
            "SELECT * FROM students s FULL JOIN classes c ON s.class_id = c.id;",
            "SELECT * FROM students s CROSS JOIN classes c ON s.class_id = c.id;",
            "SELECT s.name FROM students s JOIN classes c ON s.class_id = c.id ORDER BY s.id;",
            "SELECT DISTINCT s.class_id FROM students s;",
            "SELECT s.class_id FROM students s GROUP BY s.class_id;",
            "SELECT s.name FROM students s LIMIT 2;",
        ]:
            with self.subTest(sql=bad_sql):
                with self.assertRaises(DatabaseError):
                    self.db.execute(bad_sql)


if __name__ == "__main__":
    unittest.main()
