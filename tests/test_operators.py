"""Sort、Limit、Distinct 算子的单元测试。"""

from collections.abc import Iterator
from dataclasses import FrozenInstanceError
import unittest

from touchdb.catalog import Row
from touchdb.errors import DatabaseError
from touchdb.execution.expressions import Evaluator
from touchdb.execution.operators import (
    Distinct,
    Filter,
    Limit,
    Project,
    Scan,
    Sort,
    SortKey,
)


def column(index: int) -> Evaluator:
    """返回读取行中第 index 列的求值器。"""
    return lambda row: row[index]


def counting_source(rows: list[Row], pulled_rows: list[Row]) -> Iterator[Row]:
    """每向下游交出一行就记一笔，用来检查算子到底从上游拉取了多少行。"""
    for row in rows:
        pulled_rows.append(row)
        yield row


class TestSort(unittest.TestCase):
    """验证 Sort 的升降序、NULL 位置、多键稳定排序和类型错误处理。"""

    def test_single_key_ascending_and_descending(self) -> None:
        rows = [(3, "c"), (1, "a"), (2, "b")]
        ascending = Sort(rows, (SortKey(column(0)),))
        self.assertEqual(list(ascending), [(1, "a"), (2, "b"), (3, "c")])
        descending = Sort(rows, (SortKey(column(0), descending=True),))
        self.assertEqual(list(descending), [(3, "c"), (2, "b"), (1, "a")])

    def test_default_null_position_follows_sqlite(self) -> None:
        rows = [(2,), (None,), (1,), (None,)]
        ascending = Sort(rows, (SortKey(column(0)),))
        self.assertEqual(list(ascending), [(None,), (None,), (1,), (2,)])
        descending = Sort(rows, (SortKey(column(0), descending=True),))
        self.assertEqual(list(descending), [(2,), (1,), (None,), (None,)])

    def test_explicit_null_position(self) -> None:
        rows = [(2,), (None,), (1,)]
        cases = [
            (False, True, [(None,), (1,), (2,)]),
            (False, False, [(1,), (2,), (None,)]),
            (True, True, [(None,), (2,), (1,)]),
            (True, False, [(2,), (1,), (None,)]),
        ]
        for descending, nulls_first, expected in cases:
            with self.subTest(descending=descending, nulls_first=nulls_first):
                key = SortKey(column(0), descending, nulls_first)
                self.assertEqual(list(Sort(rows, (key,))), expected)

    def test_multiple_keys_with_mixed_directions(self) -> None:
        rows = [
            ("b", 1, "r1"),
            ("a", 2, "r2"),
            ("b", 3, "r3"),
            ("a", 2, "r4"),
            ("a", None, "r5"),
            ("b", 3, "r6"),
        ]
        keys = (SortKey(column(0)), SortKey(column(1), descending=True))
        # 先按第 0 列升序；同组内按第 1 列降序（NULL 在降序里排最后）；
        # 两列都相等的行保持原来的先后顺序
        self.assertEqual(
            [row[2] for row in Sort(rows, keys)],
            ["r2", "r4", "r5", "r3", "r6", "r1"],
        )

    def test_equal_keys_keep_input_order_in_both_directions(self) -> None:
        rows = [(1, "first"), (0, "zero"), (1, "second"), (1, "third")]
        ascending = Sort(rows, (SortKey(column(0)),))
        self.assertEqual(
            [row[1] for row in ascending], ["zero", "first", "second", "third"]
        )
        descending = Sort(rows, (SortKey(column(0), descending=True),))
        self.assertEqual(
            [row[1] for row in descending], ["first", "second", "third", "zero"]
        )

    def test_numbers_text_and_booleans(self) -> None:
        key = (SortKey(column(0)),)
        # int 与 float 可以混着比较
        self.assertEqual(
            list(Sort([(2,), (1.5,), (3,), (0.5,)], key)),
            [(0.5,), (1.5,), (2,), (3,)],
        )
        # 字符串按字符编码比较，大写字母排在小写字母前面
        self.assertEqual(
            list(Sort([("banana",), ("Apple",), ("cherry",)], key)),
            [("Apple",), ("banana",), ("cherry",)],
        )
        self.assertEqual(
            list(Sort([(True,), (None,), (False,)], key)),
            [(None,), (False,), (True,)],
        )

    def test_incomparable_types_in_one_key_raise_database_error(self) -> None:
        rows = [(1,), ("one",), (2,)]
        with self.assertRaises(DatabaseError) as context:
            list(Sort(rows, (SortKey(column(0)),)))
        self.assertIn("无法相互比较", str(context.exception))

    def test_empty_input_and_no_keys(self) -> None:
        self.assertEqual(list(Sort([], (SortKey(column(0)),))), [])
        rows = [(2,), (1,)]
        self.assertEqual(list(Sort(rows, ())), rows)

    def test_sort_key_is_frozen(self) -> None:
        key = SortKey(column(0))
        self.assertFalse(key.descending)
        self.assertIsNone(key.nulls_first)
        with self.assertRaises(FrozenInstanceError):
            key.descending = True  # type: ignore[misc]


class TestLimit(unittest.TestCase):
    """验证 Limit 的 count/offset 组合、提前停止拉取和参数校验。"""

    def setUp(self) -> None:
        self.rows = [(number,) for number in range(10)]

    def test_count_and_offset_combinations(self) -> None:
        cases = [
            (3, 0, [(0,), (1,), (2,)]),
            (3, 4, [(4,), (5,), (6,)]),
            (None, 7, [(7,), (8,), (9,)]),
            (None, 0, self.rows),
            (5, 8, [(8,), (9,)]),
            (3, 20, []),
            (0, 2, []),
        ]
        for count, offset, expected in cases:
            with self.subTest(count=count, offset=offset):
                self.assertEqual(list(Limit(self.rows, count, offset)), expected)

    def test_stops_pulling_once_count_is_reached(self) -> None:
        pulled_rows: list[Row] = []
        limit = Limit(counting_source(self.rows, pulled_rows), count=2)
        iterator = iter(limit)
        self.assertEqual(next(iterator), (0,))
        self.assertEqual(next(iterator), (1,))
        self.assertEqual(len(pulled_rows), 2)
        with self.assertRaises(StopIteration):
            next(iterator)
        self.assertEqual(len(pulled_rows), 2)

    def test_pulls_exactly_offset_plus_count_rows(self) -> None:
        pulled_rows: list[Row] = []
        limit = Limit(counting_source(self.rows, pulled_rows), count=3, offset=4)
        self.assertEqual(list(limit), [(4,), (5,), (6,)])
        self.assertEqual(len(pulled_rows), 7)

    def test_zero_count_does_not_touch_upstream(self) -> None:
        pulled_rows: list[Row] = []
        limit = Limit(counting_source(self.rows, pulled_rows), count=0, offset=3)
        self.assertEqual(list(limit), [])
        self.assertEqual(pulled_rows, [])

    def test_negative_count_or_offset_is_rejected_on_construction(self) -> None:
        with self.assertRaises(DatabaseError):
            Limit(self.rows, -1)
        with self.assertRaises(DatabaseError):
            Limit(self.rows, 3, -2)


class TestDistinct(unittest.TestCase):
    """验证 Distinct 保持首次出现顺序、把 NULL 视为相同并逐行输出。"""

    def test_keeps_first_occurrence_order_and_compares_whole_rows(self) -> None:
        rows = [(2, "b"), (1, "a"), (2, "b"), (2, "a"), (3, "c"), (1, "a")]
        self.assertEqual(
            list(Distinct(rows)), [(2, "b"), (1, "a"), (2, "a"), (3, "c")]
        )

    def test_null_values_are_treated_as_equal(self) -> None:
        rows = [(None, 1), (None, 1), (None, 2), (None, None), (None, None)]
        self.assertEqual(list(Distinct(rows)), [(None, 1), (None, 2), (None, None)])

    def test_empty_input(self) -> None:
        self.assertEqual(list(Distinct([])), [])

    def test_outputs_rows_without_reading_all_upstream_first(self) -> None:
        pulled_rows: list[Row] = []
        source = counting_source([(1,), (1,), (2,), (3,)], pulled_rows)
        iterator = iter(Distinct(source))
        self.assertEqual(next(iterator), (1,))
        self.assertEqual(len(pulled_rows), 1)
        self.assertEqual(next(iterator), (2,))
        self.assertEqual(len(pulled_rows), 3)


class TestOperatorPipeline(unittest.TestCase):
    """验证新算子能和已有的 Scan、Filter、Project 串成一条流水线。"""

    def test_filter_project_distinct_sort_limit(self) -> None:
        rows = [
            (1, "x", 10),
            (2, "y", None),
            (3, "x", 30),
            (4, "z", 30),
            (5, "y", 20),
            (6, "x", 30),
        ]
        filtered = Filter(Scan(rows), lambda row: row[0] > 1)
        projected = Project(filtered, (column(1), column(2)))
        # 投影后得到 (名称, 分数)，("x", 30) 出现了两次，被 Distinct 合并
        distinct = Distinct(projected)
        ordered = Sort(
            distinct,
            (SortKey(column(1), descending=True), SortKey(column(0))),
        )
        self.assertEqual(
            list(ordered),
            [("x", 30), ("z", 30), ("y", 20), ("y", None)],
        )
        limited = Limit(ordered, count=2, offset=1)
        self.assertEqual(list(limited), [("z", 30), ("y", 20)])


if __name__ == "__main__":
    unittest.main()
