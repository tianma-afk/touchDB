"""分组聚合算子 HashAggregate 与 AggregateSpec 的单元测试。"""

from dataclasses import FrozenInstanceError
import unittest

import sqlglot

from touchdb.catalog import Column, DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError
from touchdb.execution.aggregate import AggregateSpec, HashAggregate
from touchdb.execution.expressions import Evaluator, compile_expression


def column(index: int) -> Evaluator:
    """返回读取行中第 index 列的求值器。"""
    return lambda row: row[index]


def run_aggregate(
    rows: list[Row], group_indexes: tuple[int, ...], *aggregates: AggregateSpec
) -> list[Row]:
    """按给定的分组列和聚合描述执行 HashAggregate，返回全部输出行。"""
    group_evaluators = tuple(column(index) for index in group_indexes)
    return list(HashAggregate(rows, group_evaluators, aggregates))


def aggregate_first_column(
    rows: list[Row], function: str, distinct: bool = False
) -> Value:
    """不分组，对第 0 列做一次聚合，返回唯一那一行里的结果。"""
    (result_row,) = run_aggregate(
        rows, (), AggregateSpec(function, column(0), distinct)
    )
    return result_row[0]


class TestAggregateSpec(unittest.TestCase):
    """验证 AggregateSpec 统一函数名大小写，并拒绝非法组合。"""

    def test_function_name_is_normalized_to_upper_case(self) -> None:
        self.assertEqual(AggregateSpec("count", None).function, "COUNT")
        self.assertEqual(AggregateSpec("Sum", column(0)).function, "SUM")

    def test_invalid_specs_are_rejected(self) -> None:
        with self.assertRaises(DatabaseError):
            AggregateSpec("MEDIAN", column(0))
        # 只有 COUNT 可以不带参数（COUNT(*)），而且 COUNT(*) 不能去重
        for function in ["SUM", "AVG", "MIN", "MAX"]:
            with self.subTest(function=function):
                with self.assertRaises(DatabaseError):
                    AggregateSpec(function, None)
        with self.assertRaises(DatabaseError):
            AggregateSpec("COUNT", None, distinct=True)

    def test_spec_is_frozen(self) -> None:
        spec = AggregateSpec("COUNT", None)
        with self.assertRaises(FrozenInstanceError):
            spec.function = "SUM"  # type: ignore[misc]


class TestHashAggregate(unittest.TestCase):
    """验证分组、各聚合函数的语义、DISTINCT、空输入和类型错误。"""

    def test_groups_follow_first_appearance_order_and_null_is_one_group(self) -> None:
        rows = [("b", 10), ("a", 20), (None, 5), ("b", 30), (None, 15), ("a", None)]
        result = run_aggregate(
            rows,
            (0,),
            AggregateSpec("COUNT", None),
            AggregateSpec("COUNT", column(1)),
            AggregateSpec("SUM", column(1)),
        )
        # 每行 = 分组键 + 按顺序排列的聚合结果
        self.assertEqual(result, [("b", 2, 2, 40), ("a", 2, 1, 20), (None, 2, 2, 20)])

    def test_multiple_group_keys(self) -> None:
        rows = [
            ("x", 1, 10),
            ("x", 2, 20),
            ("x", 1, 30),
            ("y", 1, 40),
            ("x", None, 50),
            ("x", None, 60),
        ]
        result = run_aggregate(
            rows,
            (0, 1),
            AggregateSpec("SUM", column(2)),
            AggregateSpec("MAX", column(2)),
        )
        self.assertEqual(
            result,
            [
                ("x", 1, 40, 30),
                ("x", 2, 20, 20),
                ("y", 1, 40, 40),
                ("x", None, 110, 60),
            ],
        )

    def test_count_star_counts_all_rows_and_count_column_skips_null(self) -> None:
        rows = [(1,), (None,), (3,), (None,)]
        result = run_aggregate(
            rows, (), AggregateSpec("COUNT", None), AggregateSpec("COUNT", column(0))
        )
        self.assertEqual(result, [(4, 2)])
        # COUNT 只数非 NULL 的个数，不关心值的类型
        self.assertEqual(aggregate_first_column([("a",), (True,), (None,)], "COUNT"), 2)

    def test_sum_keeps_integer_type_unless_a_float_appears(self) -> None:
        integer_sum = aggregate_first_column([(1,), (2,), (None,)], "SUM")
        self.assertEqual(integer_sum, 3)
        self.assertIs(type(integer_sum), int)
        float_sum = aggregate_first_column([(1,), (2.5,), (None,)], "SUM")
        self.assertEqual(float_sum, 3.5)
        self.assertIs(type(float_sum), float)
        # 结果恰好是 0 时，只要有 float 参与，结果仍然是 float
        zero_sum = aggregate_first_column([(2.5,), (-2.5,)], "SUM")
        self.assertEqual(zero_sum, 0)
        self.assertIs(type(zero_sum), float)

    def test_avg_is_always_float(self) -> None:
        self.assertEqual(aggregate_first_column([(1,), (2,), (None,)], "AVG"), 1.5)
        even_average = aggregate_first_column([(2,), (4,)], "AVG")
        self.assertEqual(even_average, 3)
        self.assertIs(type(even_average), float)

    def test_min_and_max_ignore_null_for_numbers_and_text(self) -> None:
        numbers = [(2,), (None,), (3,), (1.5,)]
        self.assertEqual(aggregate_first_column(numbers, "MIN"), 1.5)
        self.assertEqual(aggregate_first_column(numbers, "MAX"), 3)
        words = [("pear",), (None,), ("apple",), ("zebra",)]
        self.assertEqual(aggregate_first_column(words, "MIN"), "apple")
        self.assertEqual(aggregate_first_column(words, "MAX"), "zebra")

    def test_without_group_by_empty_input_still_outputs_one_row(self) -> None:
        aggregates = (
            AggregateSpec("COUNT", None),
            AggregateSpec("COUNT", column(0)),
            AggregateSpec("SUM", column(0)),
            AggregateSpec("AVG", column(0)),
            AggregateSpec("MIN", column(0)),
            AggregateSpec("MAX", column(0)),
        )
        self.assertEqual(
            run_aggregate([], (), *aggregates), [(0, 0, None, None, None, None)]
        )
        # 全是 NULL 时，只有 COUNT(*) 会把这些行数进去
        self.assertEqual(
            run_aggregate([(None,), (None,)], (), *aggregates),
            [(2, 0, None, None, None, None)],
        )

    def test_group_by_with_empty_input_outputs_no_rows(self) -> None:
        self.assertEqual(run_aggregate([], (0,), AggregateSpec("COUNT", None)), [])

    def test_distinct_removes_duplicates_before_calculating(self) -> None:
        rows = [(1,), (1,), (2,), (None,), (2,), (3,)]
        expected = {"COUNT": 3, "SUM": 6, "AVG": 2.0, "MIN": 1, "MAX": 3}
        for function, expected_value in expected.items():
            with self.subTest(function=function):
                actual = aggregate_first_column(rows, function, distinct=True)
                self.assertEqual(actual, expected_value)
        # 不加 DISTINCT 时，重复的值照常参与计算
        self.assertEqual(aggregate_first_column(rows, "COUNT"), 5)
        self.assertEqual(aggregate_first_column(rows, "SUM"), 9)

    def test_distinct_is_applied_inside_each_group(self) -> None:
        rows = [("a", 1), ("a", 1), ("b", 1), ("b", 2), ("b", 2), ("a", None)]
        result = run_aggregate(
            rows,
            (0,),
            AggregateSpec("COUNT", column(1), distinct=True),
            AggregateSpec("COUNT", column(1)),
        )
        self.assertEqual(result, [("a", 1, 2), ("b", 2, 3)])

    def test_sum_and_avg_reject_text_and_boolean(self) -> None:
        for function in ["SUM", "AVG"]:
            for bad_value in ["text", True]:
                with self.subTest(function=function, bad_value=bad_value):
                    with self.assertRaises(DatabaseError):
                        aggregate_first_column([(1,), (bad_value,)], function)

    def test_min_and_max_reject_incomparable_types(self) -> None:
        for function in ["MIN", "MAX"]:
            with self.subTest(function=function):
                with self.assertRaises(DatabaseError):
                    aggregate_first_column([(1,), ("one",)], function)

    def test_works_with_compiled_sql_expressions(self) -> None:
        schema = TableSchema(
            name="orders",
            columns=(
                Column("customer", DataType.TEXT),
                Column("price", DataType.REAL),
                Column("quantity", DataType.INTEGER),
            ),
        )

        def compile_sql(text: str) -> Evaluator:
            return compile_expression(sqlglot.parse_one(text, read="sqlite"), schema)

        rows = [("ann", 2.5, 2), ("bob", 1.0, 3), ("ann", 4.0, 1), ("bob", None, 5)]
        aggregate = HashAggregate(
            rows,
            (compile_sql("customer"),),
            (
                AggregateSpec("SUM", compile_sql("price * quantity")),
                AggregateSpec("COUNT", None),
            ),
        )
        self.assertEqual(list(aggregate), [("ann", 9.0, 2), ("bob", 3.0, 2)])


if __name__ == "__main__":
    unittest.main()
