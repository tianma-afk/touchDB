"""连接算子 NestedLoopJoin 与 HashJoin 的单元测试。"""

from collections.abc import Callable, Iterable, Iterator
import operator
import random
import unittest

from touchdb.catalog import Row, Value
from touchdb.errors import DatabaseError
from touchdb.execution.expressions import Evaluator, truth
from touchdb.execution.join import HashJoin, JoinType, NestedLoopJoin

type KeyPairs = tuple[tuple[int, int], ...]


def column(index: int) -> Evaluator:
    """返回读取行中第 index 列的求值器。"""
    return lambda row: row[index]


def compare(
    left_index: int, right_index: int, comparator: Callable[[Value, Value], bool]
) -> Evaluator:
    """在拼接行上比较两列，模拟 SQL 的语义：任何一侧是 NULL 就返回 NULL。"""

    def evaluate(row: Row) -> bool | None:
        left_value = row[left_index]
        right_value = row[right_index]
        if left_value is None or right_value is None:
            return None
        return comparator(left_value, right_value)

    return evaluate


def equals(left_index: int, right_index: int) -> Evaluator:
    return compare(left_index, right_index, operator.eq)


def less_than(left_index: int, right_index: int) -> Evaluator:
    return compare(left_index, right_index, operator.lt)


def all_true(*conditions: Evaluator) -> Evaluator:
    """用 AND 连接多个条件：每个条件都明确为 True 才算 True。"""
    return lambda row: all(truth(condition(row)) is True for condition in conditions)


def counting_source(rows: list[Row], pulled_rows: list[Row]) -> Iterator[Row]:
    """每向下游交出一行就记一笔，用来检查算子从上游拉取了多少行。"""
    for row in rows:
        pulled_rows.append(row)
        yield row


def build_equal_joins(
    left_rows: Iterable[Row],
    right_rows: Iterable[Row],
    join_type: JoinType,
    *,
    key_pairs: KeyPairs = ((0, 0),),
    left_width: int = 2,
    right_width: int = 2,
    extra_condition: Evaluator | None = None,
) -> dict[str, NestedLoopJoin | HashJoin]:
    """用同一组等值键和额外条件，构造一对等价的嵌套循环连接与哈希连接。"""
    # 嵌套循环连接的条件写在拼接行上，所以右列的下标要加上左行的宽度
    conditions = [
        equals(left_index, left_width + right_index)
        for left_index, right_index in key_pairs
    ]
    if extra_condition is not None:
        conditions.append(extra_condition)
    return {
        "NestedLoopJoin": NestedLoopJoin(
            left_rows, right_rows, all_true(*conditions), join_type, right_width
        ),
        "HashJoin": HashJoin(
            left_rows,
            right_rows,
            tuple(column(left_index) for left_index, _ in key_pairs),
            tuple(column(right_index) for _, right_index in key_pairs),
            join_type,
            right_width,
            extra_condition,
        ),
    }


class TestEqualJoins(unittest.TestCase):
    """同一个等值连接分别交给两种算法执行，结果必须完全相同。"""

    def run_both(
        self,
        left_rows: list[Row],
        right_rows: list[Row],
        join_type: JoinType,
        **options,
    ) -> list[Row]:
        """用两种连接算法各执行一次，确认输出一致后返回结果。"""
        joins = build_equal_joins(left_rows, right_rows, join_type, **options)
        nested_rows = list(joins["NestedLoopJoin"])
        self.assertEqual(list(joins["HashJoin"]), nested_rows)
        return nested_rows

    def test_inner_and_left_results_with_duplicate_right_keys(self) -> None:
        left_rows = [(1, "a"), (2, "b"), (3, "c")]
        right_rows = [(2, "x"), (3, "y"), (3, "z"), (4, "w")]
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.INNER),
            [(2, "b", 2, "x"), (3, "c", 3, "y"), (3, "c", 3, "z")],
        )
        # LEFT 连接额外保留没有匹配的左行，输出顺序仍然跟着左表走
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.LEFT),
            [
                (1, "a", None, None),
                (2, "b", 2, "x"),
                (3, "c", 3, "y"),
                (3, "c", 3, "z"),
            ],
        )

    def test_left_join_pads_with_as_many_nulls_as_right_width(self) -> None:
        result = self.run_both(
            [(1,), (2,)], [(2, "x", True)], JoinType.LEFT, left_width=1, right_width=3
        )
        self.assertEqual(result, [(1, None, None, None), (2, 2, "x", True)])

    def test_null_keys_never_match(self) -> None:
        left_rows = [(None, "l1"), (1, "l2"), (None, "l3")]
        right_rows = [(None, "r1"), (1, "r2")]
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.INNER), [(1, "l2", 1, "r2")]
        )
        # LEFT 连接里键为 NULL 的左行没有匹配，仍然要补 NULL 输出
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.LEFT),
            [(None, "l1", None, None), (1, "l2", 1, "r2"), (None, "l3", None, None)],
        )

    def test_multi_key_join_needs_every_key_to_match(self) -> None:
        left_rows = [(1, "a", "l1"), (1, "b", "l2"), (2, "a", "l3"), (None, "a", "l4")]
        right_rows = [
            (1, "a", "r1"),
            (2, "a", "r2"),
            (1, "c", "r3"),
            (None, "a", "r4"),
            (2, None, "r5"),
        ]
        options = {"key_pairs": ((0, 0), (1, 1)), "left_width": 3, "right_width": 3}
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.INNER, **options),
            [(1, "a", "l1", 1, "a", "r1"), (2, "a", "l3", 2, "a", "r2")],
        )
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.LEFT, **options),
            [
                (1, "a", "l1", 1, "a", "r1"),
                (1, "b", "l2", None, None, None),
                (2, "a", "l3", 2, "a", "r2"),
                (None, "a", "l4", None, None, None),
            ],
        )

    def test_extra_condition_decides_whether_equal_keys_really_match(self) -> None:
        # 相当于 ON left.id = right.id AND left.score < right.score
        left_rows = [(1, 10), (2, 50), (3, 5)]
        right_rows = [(1, 20), (1, 5), (2, 40), (3, None)]
        options = {"extra_condition": less_than(1, 3)}
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.INNER, **options),
            [(1, 10, 1, 20)],
        )
        # 键相等但额外条件不成立（或结果为 NULL）的左行，在 LEFT 连接里补 NULL
        self.assertEqual(
            self.run_both(left_rows, right_rows, JoinType.LEFT, **options),
            [(1, 10, 1, 20), (2, 50, None, None), (3, 5, None, None)],
        )

    def test_empty_right_side_and_empty_left_side(self) -> None:
        rows = [(1, "a"), (2, "b")]
        self.assertEqual(self.run_both(rows, [], JoinType.INNER), [])
        self.assertEqual(
            self.run_both(rows, [], JoinType.LEFT),
            [(1, "a", None, None), (2, "b", None, None)],
        )
        self.assertEqual(self.run_both([], rows, JoinType.INNER), [])
        self.assertEqual(self.run_both([], rows, JoinType.LEFT), [])

    def test_right_side_is_read_once_and_left_side_is_streamed(self) -> None:
        left_rows = [(1,), (2,), (3,)]
        right_rows = [(1,), (2,), (2,), (3,)]
        for name in ("NestedLoopJoin", "HashJoin"):
            with self.subTest(join=name):
                pulled_left: list[Row] = []
                pulled_right: list[Row] = []
                join = build_equal_joins(
                    counting_source(left_rows, pulled_left),
                    counting_source(right_rows, pulled_right),
                    JoinType.INNER,
                    left_width=1,
                    right_width=1,
                )[name]
                iterator = iter(join)
                self.assertEqual(next(iterator), (1, 1))
                # 输出第一行时右表已经读完，而左表才拉取了第一行
                self.assertEqual(len(pulled_right), 4)
                self.assertEqual(len(pulled_left), 1)
                self.assertEqual(list(iterator), [(2, 2), (2, 2), (3, 3)])
                # 全部输出后，两边每一行仍然只被读取了一次
                self.assertEqual(len(pulled_right), 4)
                self.assertEqual(len(pulled_left), 3)

    def test_random_data_gives_identical_results(self) -> None:
        generator = random.Random(20261201)
        # 键的取值很集中（2 与 2.0 相等），所以会出现大量重复键和 NULL
        key_choices = [None, 1, 2, 2.0, 3, 4]

        def random_rows(row_count: int, tag: str) -> list[Row]:
            return [
                (
                    generator.choice(key_choices),
                    generator.choice(key_choices),
                    f"{tag}{number}",
                )
                for number in range(row_count)
            ]

        # 每种写法对应 (连接键对, 额外条件)，拼接行里右行从下标 3 开始
        variants = [
            (((0, 0),), None),
            (((0, 0), (1, 1)), None),
            (((0, 0),), less_than(1, 4)),
        ]
        sizes = [(0, 0), (0, 6), (6, 0), (1, 1), (12, 9), (40, 30), (25, 60)]
        inner_row_total = 0
        for left_count, right_count in sizes:
            left_rows = random_rows(left_count, "L")
            right_rows = random_rows(right_count, "R")
            for join_type in JoinType:
                for key_pairs, extra_condition in variants:
                    with self.subTest(
                        sizes=(left_count, right_count),
                        join_type=join_type,
                        key_pairs=key_pairs,
                        has_extra=extra_condition is not None,
                    ):
                        rows = self.run_both(
                            left_rows,
                            right_rows,
                            join_type,
                            key_pairs=key_pairs,
                            left_width=3,
                            right_width=3,
                            extra_condition=extra_condition,
                        )
                        if join_type == JoinType.INNER:
                            inner_row_total += len(rows)
        # 确认随机数据确实产生了足够多的匹配，避免测试空转
        self.assertGreater(inner_row_total, 100)


class TestNestedLoopJoin(unittest.TestCase):
    """验证嵌套循环连接独有的能力：没有条件的笛卡尔积和任意比较条件。"""

    def test_cartesian_product_without_condition(self) -> None:
        left_rows = [(1,), (2,)]
        right_rows = [("a",), ("b",), ("c",)]
        inner = NestedLoopJoin(left_rows, right_rows, None, JoinType.INNER, 1)
        self.assertEqual(
            list(inner),
            [(1, "a"), (1, "b"), (1, "c"), (2, "a"), (2, "b"), (2, "c")],
        )
        # 右表为空时，LEFT 连接仍然保留每个左行
        left_join = NestedLoopJoin(left_rows, [], None, JoinType.LEFT, 1)
        self.assertEqual(list(left_join), [(1, None), (2, None)])

    def test_condition_can_be_any_comparison(self) -> None:
        left_rows = [(1,), (5,)]
        right_rows = [(3,), (4,), (6,)]
        # 相当于 ON left.a < right.b
        join = NestedLoopJoin(left_rows, right_rows, less_than(0, 1), JoinType.INNER, 1)
        self.assertEqual(list(join), [(1, 3), (1, 4), (1, 6), (5, 6)])


class TestHashJoin(unittest.TestCase):
    """验证哈希连接独有的行为：布尔键不匹配数字、文本键不匹配数字，以及连接键数量校验。"""

    def make_join(
        self, left_rows: list[Row], right_rows: list[Row], join_type: JoinType
    ) -> HashJoin:
        """对两边的第 0 列做等值连接，右行有 2 列。"""
        return HashJoin(left_rows, right_rows, (column(0),), (column(0),), join_type, 2)

    def test_boolean_keys_never_match_numbers(self) -> None:
        left_rows = [(True,), (False,), (1,), (0,)]
        right_rows = [
            (1, "one"),
            (0, "zero"),
            (True, "true"),
            (False, "false"),
            (1.0, "float one"),
        ]
        # True 只匹配 True，1 只匹配 1 和 1.0（两者相等），False 与 0 同理
        self.assertEqual(
            list(self.make_join(left_rows, right_rows, JoinType.INNER)),
            [
                (True, True, "true"),
                (False, False, "false"),
                (1, 1, "one"),
                (1, 1.0, "float one"),
                (0, 0, "zero"),
            ],
        )
        # LEFT 连接里没有匹配到的布尔左行照样补 NULL
        left_join = self.make_join([(True,)], [(1, "one")], JoinType.LEFT)
        self.assertEqual(list(left_join), [(True, None, None)])

    def test_text_keys_never_match_numbers(self) -> None:
        join = self.make_join([("1",), (1,)], [(1, "one")], JoinType.INNER)
        self.assertEqual(list(join), [(1, 1, "one")])

    def test_mismatched_key_counts_are_rejected(self) -> None:
        with self.assertRaises(DatabaseError):
            HashJoin([], [], (column(0), column(1)), (column(0),), JoinType.INNER, 1)


if __name__ == "__main__":
    unittest.main()
