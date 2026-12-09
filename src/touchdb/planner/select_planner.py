"""SELECT 执行计划生成：拼装 Scan / Join -> Filter -> Project 算子树。"""

from collections.abc import Iterable
from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import Row, Scope
from touchdb.execution import Filter, HashJoin, NestedLoopJoin, Project, Scan
from touchdb.execution.expressions import compile_expression
from touchdb.planner.select_binder import BoundJoin, bind_select
from touchdb.storage import CatalogStorage


@dataclass(frozen=True)
class SelectPlan:
    """SELECT 的执行计划：输出列名及算子树根节点（迭代根节点逐行产出结果）。"""

    column_names: tuple[str, ...]
    root: Iterable[Row]


def _split_conjuncts(node: exp.Expression) -> list[exp.Expression]:
    """按顶层 AND 拆分子条件并剥离外层括号。"""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _split_conjuncts(node.this) + _split_conjuncts(node.expression)
    return [node]


def _combine_conjuncts(nodes: list[exp.Expression]) -> exp.Expression | None:
    """将若干子条件重新用 AND 拼回单个表达式。"""
    if not nodes:
        return None
    result = nodes[0]
    for node in nodes[1:]:
        result = exp.And(this=result, expression=node)
    return result


def _expr_side(node: exp.Expression, scope_after: Scope, left_width: int) -> str:
    """判断表达式引用的列位于连接左侧、右侧、两侧还是常量。"""
    indices = [scope_after.resolve_column(col.table, col.name) for col in node.find_all(exp.Column)]
    if not indices:
        return "const"
    has_left = any(idx < left_width for idx in indices)
    has_right = any(idx >= left_width for idx in indices)
    if has_left and has_right:
        return "both"
    return "left" if has_left else "right"


def _build_join_operator(
    left: Iterable[Row],
    right: Iterable[Row],
    join: BoundJoin,
) -> Iterable[Row]:
    """根据 ON 条件是否包含左右等值键，自动选择 HashJoin 或 NestedLoopJoin。"""
    right_width = len(join.schema.columns)
    if join.on is None:
        return NestedLoopJoin(
            left=left,
            right=right,
            condition=None,
            join_type=join.join_type,
            right_width=right_width,
        )

    left_width = join.scope_before.width
    left_key_exprs: list[exp.Expression] = []
    right_key_exprs: list[exp.Expression] = []
    extra_exprs: list[exp.Expression] = []

    for conjunct in _split_conjuncts(join.on):
        if isinstance(conjunct, exp.EQ):
            left_side = _expr_side(conjunct.this, join.scope_after, left_width)
            right_side = _expr_side(conjunct.expression, join.scope_after, left_width)
            if left_side == "left" and right_side == "right":
                left_key_exprs.append(conjunct.this)
                right_key_exprs.append(conjunct.expression)
                continue
            if left_side == "right" and right_side == "left":
                left_key_exprs.append(conjunct.expression)
                right_key_exprs.append(conjunct.this)
                continue
        extra_exprs.append(conjunct)

    if left_key_exprs:
        right_scope = Scope.of_table(join.schema, join.alias)
        left_keys = tuple(compile_expression(expr, join.scope_before) for expr in left_key_exprs)
        right_keys = tuple(compile_expression(expr, right_scope) for expr in right_key_exprs)
        extra_node = _combine_conjuncts(extra_exprs)
        extra_cond = (
            compile_expression(extra_node, join.scope_after) if extra_node is not None else None
        )
        return HashJoin(
            left=left,
            right=right,
            left_keys=left_keys,
            right_keys=right_keys,
            join_type=join.join_type,
            right_width=right_width,
            extra_condition=extra_cond,
        )

    condition = compile_expression(join.on, join.scope_after)
    return NestedLoopJoin(
        left=left,
        right=right,
        condition=condition,
        join_type=join.join_type,
        right_width=right_width,
    )


def build_select_plan(statement: exp.Select, storage: CatalogStorage) -> SelectPlan:
    """绑定 SELECT 并拼装算子树：Scan/Join -> (可选 Filter) -> Project。"""
    bound = bind_select(statement, storage.get_schema)
    scope = bound.scope

    # 提前编译全部投影表达式，确保空表遇到非法表达式时也能立刻报错
    evaluators = tuple(compile_expression(item.expression, scope) for item in bound.items)

    base_heap = storage.get_heap(scope.tables[0].schema.name)
    root: Iterable[Row] = Scan(base_heap.iter_rows())
    for join in bound.joins:
        right_heap = storage.get_heap(join.schema.name)
        root = _build_join_operator(root, Scan(right_heap.iter_rows()), join)

    if bound.where is not None:
        predicate = compile_expression(bound.where, scope)
        root = Filter(source=root, predicate=predicate)
    root = Project(source=root, evaluators=evaluators)

    column_names = tuple(item.name for item in bound.items)
    return SelectPlan(column_names=column_names, root=root)
