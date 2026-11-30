"""Small execution operators, joined together using Python iterators."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from touchdb.catalog import Row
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
