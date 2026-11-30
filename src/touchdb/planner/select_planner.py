"""SELECT 的规划：把绑定结果拼成 Scan、Filter、Project 组成的算子树。"""

from collections.abc import Iterable
from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import Row
from touchdb.execution import Filter, Project, Scan
from touchdb.execution.expressions import compile_expression
from touchdb.planner.select_binder import bind_select
from touchdb.storage import CatalogStorage


@dataclass(frozen=True)
class SelectPlan:
    """SELECT 的执行计划：输出列名，以及算子树的根节点（迭代根节点就会逐行产出结果）。"""

    column_names: tuple[str, ...]
    root: Iterable[Row]


def build_select_plan(statement: exp.Select, storage: CatalogStorage) -> SelectPlan:
    """绑定 SELECT 并拼装算子树：Scan 读表，有 WHERE 就加 Filter，最后用 Project 算出输出列。"""
    bound = bind_select(statement, storage.get_schema)
    scope = bound.scope

    # 表达式在建计划时就全部编译好，这样不支持的写法即使表是空的也会立刻报错
    evaluators = tuple(
        compile_expression(item.expression, scope) for item in bound.items
    )

    # 目前只支持单表，Scope 里只有 FROM 的那一张表
    heap = storage.get_heap(scope.tables[0].schema.name)
    root: Iterable[Row] = Scan(heap.iter_rows())
    if bound.where is not None:
        predicate = compile_expression(bound.where, scope)
        root = Filter(source=root, predicate=predicate)
    root = Project(source=root, evaluators=evaluators)

    column_names = tuple(item.name for item in bound.items)
    return SelectPlan(column_names=column_names, root=root)
