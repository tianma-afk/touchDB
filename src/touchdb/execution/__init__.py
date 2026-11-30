"""基于迭代器的执行算子。"""

from touchdb.execution.aggregate import AggregateSpec, HashAggregate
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
    "Limit",
    "Project",
    "Scan",
    "Sort",
    "SortKey",
]
