"""聚合算子、分组算子"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from touchdb.catalog import Row, Value
from touchdb.errors import DatabaseError
from touchdb.execution.expressions import Evaluator

_SUPPORTED_FUNCTIONS = ("COUNT", "SUM", "AVG", "MIN", "MAX")


@dataclass(frozen=True)
class AggregateSpec:
    """聚合函数的描述：函数名、参数求值器，以及是否去重。"""

    #函数名
    function: str
    #参数求值器，None 表示 COUNT(*)，其他函数必须指定参数
    argument: Evaluator | None
    # 是否先去重再计算，True 表示只计算不同的值，False 表示所有值都参与计算
    distinct: bool = False

    def __post_init__(self) -> None:
        function_name = self.function.upper()
        if function_name not in _SUPPORTED_FUNCTIONS:
            raise DatabaseError(f"不支持的聚合函数: {self.function}")
        if self.argument is None:
            if function_name != "COUNT":
                raise DatabaseError(
                    f"{function_name} 必须指定参数，只有 COUNT 可以写成 COUNT(*)"
                )
            if self.distinct:
                raise DatabaseError("COUNT(*) 不支持 DISTINCT")
        object.__setattr__(self, "function", function_name)


def _require_number(value: Value, function: str) -> int | float:
    """检查参与 SUM 或 AVG 的值是否为数值类型"""
    #此处使用type(value)而不是isinstance(value, (int, float))，因为 bool 是 int 的子类，True/False 也会被当作 1/0 参与计算
    if type(value) not in (int, float):
        raise DatabaseError(
            f"{function} 只能作用于数值类型，收到 '{type(value).__name__}'"
        )
    return value


class _Accumulator:
    """聚合函数计算器，每读入一行调用一次 add，最后通过 result 获取结果。"""

    def __init__(self, spec: AggregateSpec) -> None:
        self._spec = spec
        # 对于COUNT(*) ，_count是读过的行数，对于其余函数，_count是参与计算的非 NULL 值的个数
        self._count = 0
        # 从整数 0 开始累加：全是整数时结果保持 int，一旦加入 float 就自动变成 float
        self._total: int | float = 0
        self._extreme: Any = None
        self._seen_values: set[Value] = set()

    def add(self, row: Row) -> None:
        """加入一行数据，就更新一次状态。"""
        if self._spec.argument is None:
            self._count += 1
            return

        value = self._spec.argument(row)
        # 除了 COUNT(*)，所有聚合函数都忽略 NULL
        if value is None:
            return
        # DISTINCT 在每个分组内单独去重：见过的值不再计入
        if self._spec.distinct:
            if value in self._seen_values:
                return
            self._seen_values.add(value)

        self._count += 1
        function = self._spec.function
        if function in ("SUM", "AVG"):
            self._total += _require_number(value, function)
        elif function in ("MIN", "MAX"):
            self._update_extreme(value)

    def _update_extreme(self, value: Value) -> None:
        """用新值更新当前的最小值或最大值。"""
        # 还没有记录过最值时，第一个非 NULL 值直接成为最值
        if self._extreme is None:
            self._extreme = value
            return

        try:
            if self._spec.function == "MIN":
                is_new_extreme = value < self._extreme
            else:
                is_new_extreme = value > self._extreme
        except TypeError as error:
            raise DatabaseError(
                f"{self._spec.function} 遇到无法比较的类型: "
                f"'{type(self._extreme).__name__}' 与 '{type(value).__name__}'"
            ) from error
        if is_new_extreme:
            self._extreme = value

    def result(self) -> Value:
        """返回这个分组当前的聚合结果。"""
        function = self._spec.function
        if function == "COUNT":
            return self._count
        # 没有任何非 NULL 值时，SUM、AVG、MIN、MAX 都返回 NULL
        if self._count == 0:
            return None
        if function == "SUM":
            return self._total
        if function == "AVG":
            # 用 / 做真除法，结果为 float 类型
            return self._total / self._count
        return self._extreme


@dataclass
class HashAggregate:
    """通过字典哈希实现分组，每个分组输出一行，输出一行的内容是各分组键的值加上各聚合的结果。"""

    source: Iterable[Row]
    group_evaluators: tuple[Evaluator, ...]
    aggregates: tuple[AggregateSpec, ...]

    def __iter__(self) -> Iterator[Row]:
        # 字典会记住插入顺序，所以分组按首次出现的顺序输出；
        # NULL 在元组里也相等，因此 NULL 会落进同一个分组
        groups: dict[Row, list[_Accumulator]] = {}
        for row in self.source:
            group_key = tuple(evaluator(row) for evaluator in self.group_evaluators)
            if group_key not in groups:
                groups[group_key] = self._new_accumulators()
            for accumulator in groups[group_key]:
                accumulator.add(row)

        # 没有 GROUP BY 时整张表算作一个分组，即使上游一行都没有也要输出一行结果
        if not self.group_evaluators and not groups:
            groups[()] = self._new_accumulators()

        for group_key, accumulators in groups.items():
            results = tuple(accumulator.result() for accumulator in accumulators)
            yield group_key + results
    #SELECT city, COUNT(*), SUM(price) FROM orders GROUP BY city
    # 行	city	price
    # 1	   北京	    10
    # 2	   上海	    20
    # 3	   北京	    30

    def _new_accumulators(self) -> list[_Accumulator]:
        """为一个新分组创建与各聚合函数一一对应的累加器。"""
        return [_Accumulator(spec) for spec in self.aggregates]
