"""SELECT 语句的语义绑定：支持单表与多表 JOIN、表别名、列投影与 WHERE 条件。"""

from collections.abc import Callable
from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import Scope, TableSchema
from touchdb.errors import DatabaseError
from touchdb.execution import JoinType
from touchdb.parser import check_arguments


@dataclass(frozen=True)
class SelectItem:
    """SELECT 列表中的一项：待求值表达式与输出列名。"""

    expression: exp.Expression
    name: str


@dataclass(frozen=True)
class BoundJoin:
    """绑定完成后的单个 JOIN 步骤。"""

    schema: TableSchema
    alias: str | None
    join_type: JoinType
    on: exp.Expression | None
    scope_before: Scope
    scope_after: Scope


@dataclass(frozen=True)
class BoundSelect:
    """绑定完成后的 SELECT：查询作用域、JOIN 步骤、输出列及可选 WHERE 条件。"""

    scope: Scope
    items: tuple[SelectItem, ...]
    where: exp.Expression | None
    joins: tuple[BoundJoin, ...] = ()


def bind_select(
    statement: exp.Select, lookup_schema: Callable[[str], TableSchema]
) -> BoundSelect:
    """校验并绑定 SELECT 语句（仅支持 FROM / JOIN / WHERE / 投影）。"""
    check_arguments(statement, {"expressions", "from_", "joins", "where"})
    scope, joins = _bind_from_and_joins(statement, lookup_schema)

    if not statement.expressions:
        raise DatabaseError("SELECT 必须至少指定一个输出列")
    items: list[SelectItem] = []
    for node in statement.expressions:
        items.extend(_bind_item(node, scope))

    where_clause = statement.args.get("where")
    where = None
    if where_clause is not None:
        if not isinstance(where_clause, exp.Where) or where_clause.this is None:
            raise DatabaseError(f"无效的 WHERE 子句: {where_clause}")
        check_arguments(where_clause, {"this"})
        _validate_columns(where_clause.this, scope)
        where = where_clause.this

    return BoundSelect(scope=scope, items=tuple(items), where=where, joins=tuple(joins))


def _extract_table_and_alias(
    table: exp.Expression, lookup_schema: Callable[[str], TableSchema]
) -> tuple[TableSchema, str | None]:
    """解析单个表节点及可选别名。"""
    if not isinstance(table, exp.Table) or not table.name:
        raise DatabaseError("FROM / JOIN 仅支持有效的表名")
    check_arguments(table, {"this", "alias"})

    alias_node = table.args.get("alias")
    alias: str | None = None
    if alias_node is not None:
        check_arguments(alias_node, {"this"})
        if not alias_node.name:
            raise DatabaseError(f"无效的表别名: {alias_node}")
        alias = alias_node.name

    return lookup_schema(table.name), alias


def _bind_from_and_joins(
    statement: exp.Select, lookup_schema: Callable[[str], TableSchema]
) -> tuple[Scope, list[BoundJoin]]:
    """解析 FROM 基表及所有 JOIN 子句，逐步扩展 Scope。"""
    from_clause = statement.args.get("from_")
    if not isinstance(from_clause, exp.From):
        raise DatabaseError("SELECT 语句必须包含 FROM 子句")
    check_arguments(from_clause, {"this"})

    base_schema, base_alias = _extract_table_and_alias(from_clause.this, lookup_schema)
    scope = Scope.of_table(base_schema, base_alias)

    bound_joins: list[BoundJoin] = []
    for join_node in statement.args.get("joins") or []:
        if not isinstance(join_node, exp.Join):
            raise DatabaseError(f"无效的 JOIN 子句: {join_node}")
        check_arguments(join_node, {"this", "side", "kind", "on"})

        side = (join_node.args.get("side") or "").upper()
        kind = (join_node.args.get("kind") or "").upper()
        on_expr = join_node.args.get("on")

        if side == "LEFT":
            if kind not in ("", "OUTER"):
                raise DatabaseError(f"不支持的连接类型: {side} {kind}")
            join_type = JoinType.LEFT
        elif side == "":
            if kind == "CROSS":
                if on_expr is not None:
                    raise DatabaseError("CROSS JOIN 不允许指定 ON 条件")
                join_type = JoinType.INNER
            elif kind in ("", "INNER"):
                join_type = JoinType.INNER
            else:
                raise DatabaseError(f"不支持的连接类型: {kind}")
        else:
            raise DatabaseError(f"不支持的连接类型: {side} {kind}".strip())

        right_schema, right_alias = _extract_table_and_alias(join_node.this, lookup_schema)
        scope_before = scope
        scope = scope.with_table(right_schema, right_alias)

        if on_expr is not None:
            _validate_columns(on_expr, scope)

        bound_joins.append(
            BoundJoin(
                schema=right_schema,
                alias=right_alias,
                join_type=join_type,
                on=on_expr,
                scope_before=scope_before,
                scope_after=scope,
            )
        )

    return scope, bound_joins


def _expand_star(scope: Scope, table_name: str | None) -> list[SelectItem]:
    """将 * 或 t.* 展开为带表名限定的列引用列表。"""
    return [
        SelectItem(
            expression=exp.Column(
                this=exp.Identifier(this=col.name, quoted=False),
                table=exp.Identifier(this=tbl.alias, quoted=False),
            ),
            name=col.name,
        )
        for tbl, col in scope.expand_star(table_name)
    ]


def _bind_item(node: exp.Expression, scope: Scope) -> list[SelectItem]:
    """绑定 SELECT 中的单项：支持 *、t.*、expr AS alias 及普通表达式。"""
    if isinstance(node, exp.Star):
        check_arguments(node, set())
        return _expand_star(scope, None)
    if isinstance(node, exp.Column) and isinstance(node.this, exp.Star):
        check_arguments(node, {"this", "table"})
        check_arguments(node.this, set())
        return _expand_star(scope, node.table)

    if isinstance(node, exp.Alias):
        check_arguments(node, {"this", "alias"})
        alias_node = node.args.get("alias")
        target = node.this
        if not isinstance(alias_node, exp.Identifier) or not alias_node.name:
            raise DatabaseError(f"无效的列别名: {node}")
        if target is None or isinstance(target, (exp.Star, exp.Alias)) or (
            isinstance(target, exp.Column) and isinstance(target.this, exp.Star)
        ):
            raise DatabaseError(f"无法为该表达式设置别名: {node}")
        _validate_columns(target, scope)
        return [SelectItem(expression=target, name=alias_node.name)]

    _validate_columns(node, scope)
    if isinstance(node, exp.Column):
        idx = scope.resolve_column(node.table, node.name)
        return [SelectItem(expression=node, name=scope.column_at(idx).name)]
    return [SelectItem(expression=node, name=node.sql(dialect="sqlite"))]


def _validate_columns(expression: exp.Expression, scope: Scope) -> None:
    """校验表达式中引用的每一列都能在 Scope 中解析。"""
    for col_node in expression.find_all(exp.Column):
        check_arguments(col_node, {"this", "table"})
        if not isinstance(col_node.this, exp.Identifier):
            raise DatabaseError(f"不支持的列表达式: {col_node}")
        scope.resolve_column(col_node.table, col_node.name)
