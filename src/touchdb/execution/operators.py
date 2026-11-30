"""Small execution operators, joined together using Python iterators."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from touchdb.catalog import Row, Value
from touchdb.errors import DatabaseError
from touchdb.execution.expressions import Evaluator, truth


@dataclass
class Scan:
    """全表顺序扫描算子，逐行输出表中的记录。"""

    rows: Iterable[Row]

    def __iter__(self) -> Iterator[Row]:
        yield from self.rows


@dataclass
class Filter:
    """条件过滤算子，仅保留谓词按 SQL 三值逻辑求值为 True 的记录。"""

    source: Iterable[Row]
    predicate: Evaluator

    def __iter__(self) -> Iterator[Row]:
        for row in self.source:
            # 只有明确为 True 才放行，False 和 None (UNKNOWN) 均过滤掉
            if truth(self.predicate(row)) is True:
                yield row


@dataclass
class Project:
    """表达式投影算子，按绑定后的求值器逐列计算每行输出。"""

    source: Iterable[Row]
    evaluators: tuple[Evaluator, ...]

    def __iter__(self) -> Iterator[Row]:
        for row in self.source:
            yield tuple(evaluator(row) for evaluator in self.evaluators)


@dataclass(frozen=True)
class SortKey:
    """单个排序键：取值求值器、是否降序，以及 NULL 排在最前还是最后。"""

    evaluator: Evaluator
    descending: bool = False
    # None 表示沿用 SQLite 习惯：NULL 视为最小，升序时排最前，降序时排最后
    nulls_first: bool | None = None

    def places_nulls_first(self) -> bool:
        """判断 NULL 是否应排在非空值前面。"""
        if self.nulls_first is not None:
            return self.nulls_first
        return not self.descending


def _sort_rows_by_key(rows: list[Row], key: SortKey) -> list[Row]:
    """按单个排序键稳定排序，NULL 行不参与比较，单独放到最前或最后。"""
    null_rows: list[Row] = []
    value_and_rows: list[tuple[Value, Row]] = []
    for row in rows:
        value = key.evaluator(row)
        if value is None:
            null_rows.append(row)
        else:
            value_and_rows.append((value, row))

    try:
        # reverse=True 时相等的元素同样保持原来的先后顺序，所以降序也是稳定的
        value_and_rows.sort(key=lambda pair: pair[0], reverse=key.descending)
    except TypeError as error:
        type_names = sorted({type(value).__name__ for value, _ in value_and_rows})
        raise DatabaseError(
            f"排序键中出现了无法相互比较的类型: {', '.join(type_names)}"
        ) from error

    sorted_rows = [row for _, row in value_and_rows]
    if key.places_nulls_first():
        return null_rows + sorted_rows
    return sorted_rows + null_rows


@dataclass
class Sort:
    """排序算子：读完上游全部行后做稳定排序，支持多个排序键且各键升降序可以不同。"""

    source: Iterable[Row]
    keys: tuple[SortKey, ...]

    def __iter__(self) -> Iterator[Row]:
        rows = list(self.source)
        # 排序是稳定的：先按最后一个键排，再依次按前面的键排，
        # 这样最终以第一个键为主，后面的键只在前面的键相等时起作用
        for key in reversed(self.keys):
            rows = _sort_rows_by_key(rows, key)
        yield from rows


@dataclass
class Limit:
    """分页算子：跳过前 offset 行，最多输出 count 行（count 为 None 表示不限制）。"""

    source: Iterable[Row]
    count: int | None
    offset: int = 0

    def __post_init__(self) -> None:
        if self.count is not None and self.count < 0:
            raise DatabaseError(f"LIMIT 不能为负数: {self.count}")
        if self.offset < 0:
            raise DatabaseError(f"OFFSET 不能为负数: {self.offset}")

    def __iter__(self) -> Iterator[Row]:
        # LIMIT 0 一行都不需要，也就不用去读上游
        if self.count == 0:
            return

        skipped_count = 0
        output_count = 0
        for row in self.source:
            if skipped_count < self.offset:
                skipped_count += 1
                continue
            yield row
            output_count += 1
            # 输出够了就立刻结束，不再向上游多拉一行
            if self.count is not None and output_count >= self.count:
                return


@dataclass
class Distinct:
    """去重算子：按整行判断重复并保留首次出现的顺序，两行里的 NULL 视为相同。"""

    source: Iterable[Row]

    def __iter__(self) -> Iterator[Row]:
        seen_rows: set[Row] = set()
        for row in self.source:
            # 元组比较时 None == None，所以 NULL 自然被当作相同的值
            if row not in seen_rows:
                seen_rows.add(row)
                yield row
