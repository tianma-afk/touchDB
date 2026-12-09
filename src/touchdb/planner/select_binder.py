"""SELECT 语句的语义绑定"""

from collections.abc import Callable
from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import Scope, TableSchema
from touchdb.errors import DatabaseError
from touchdb.parser import check_arguments


@dataclass(frozen=True)
class SelectItem:
    """SELECT 列表中的一项：待求值表达式与输出列名。"""

    expression: exp.Expression
    name: str


@dataclass(frozen=True)
class BoundSelect:
    """绑定完成后的 SELECT：查询作用域、输出列及可选 WHERE 条件。"""

    scope: Scope
    items: tuple[SelectItem, ...]
    where: exp.Expression | None


def bind_select(
    statement: exp.Select, lookup_schema: Callable[[str], TableSchema]
) -> BoundSelect:
    """校验并绑定单表 SELECT 语句。"""
    check_arguments(statement, {"expressions", "from_", "where"})
    scope = _bind_from(statement, lookup_schema)

    if not statement.expressions:
        raise DatabaseError("SELECT must list at least one column")
    items: list[SelectItem] = []
    for node in statement.expressions:
        items.extend(_bind_item(node, scope))

    where_clause = statement.args.get("where")
    where = None
    if where_clause is not None:
        if not isinstance(where_clause, exp.Where) or where_clause.this is None:
            raise DatabaseError(f"Invalid WHERE clause: {where_clause}")
        check_arguments(where_clause, {"this"})
        _validate_columns(where_clause.this, scope)
        where = where_clause.this

    return BoundSelect(scope=scope, items=tuple(items), where=where)


def _bind_from(statement: exp.Select, lookup_schema: Callable[[str], TableSchema]) -> Scope:
    """解析 FROM 中的单张表及可选别名，构造 Scope。"""
    from_clause = statement.args.get("from_")
    if not isinstance(from_clause, exp.From):
        raise DatabaseError("SELECT must have a FROM clause")
    check_arguments(from_clause, {"this"})

    table = from_clause.this
    if not isinstance(table, exp.Table) or not table.name:
        raise DatabaseError("FROM only supports a single valid table")
    check_arguments(table, {"this", "alias"})

    alias_node = table.args.get("alias")
    alias: str | None = None
    if alias_node is not None:
        check_arguments(alias_node, {"this"})
        if not alias_node.name:
            raise DatabaseError(f"Invalid table alias: {alias_node}")
        alias = alias_node.name

    return Scope.of_table(lookup_schema(table.name), alias)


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
            raise DatabaseError(f"Invalid column alias: {node}")
        if target is None or isinstance(target, (exp.Star, exp.Alias)) or (
            isinstance(target, exp.Column) and isinstance(target.this, exp.Star)
        ):
            raise DatabaseError(f"Cannot alias this expression: {node}")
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
            raise DatabaseError(f"Unsupported column expression: {col_node}")
        scope.resolve_column(col_node.table, col_node.name)
