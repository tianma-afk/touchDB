"""基于迭代器的执行算子。"""

from touchdb.execution.aggregate import AggregateSpec, HashAggregate
from touchdb.execution.join import HashJoin, JoinType, NestedLoopJoin
from touchdb.execution.operators import (
    Distinct,
    Filter,
    Limit,
    Project,
    Scan,
    Sort,
    SortKey,
)

__all__ = [
    "AggregateSpec",
    "Distinct",
    "Filter",
    "HashAggregate",
    "HashJoin",
    "JoinType",
    "Limit",
    "NestedLoopJoin",
    "Project",
    "Scan",
    "Sort",
    "SortKey",
]
