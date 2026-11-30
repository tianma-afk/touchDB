"""SELECT 语句的绑定：解析 FROM 里的表和别名，展开 *，并校验所有列引用都能解析。"""

from collections.abc import Callable
from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import Scope, TableSchema
from touchdb.errors import DatabaseError
from touchdb.parser import check_arguments


@dataclass(frozen=True)
class SelectItem:
    """SELECT 列表里的一项：要计算的表达式，以及它的输出列名。"""

    expression: exp.Expression
    name: str


@dataclass(frozen=True)
class BoundSelect:
    """绑定并校验完成后的 SELECT：查询范围、输出列，以及可选的 WHERE 条件。"""

    scope: Scope
    items: tuple[SelectItem, ...]
    where: exp.Expression | None


def bind_select(
    statement: exp.Select, lookup_schema: Callable[[str], TableSchema]
) -> BoundSelect:
    """校验并绑定单表 SELECT，lookup_schema 负责按表名取出表结构。"""
    check_arguments(statement, {"expressions", "from_", "where"})
    scope = _bind_from(statement, lookup_schema)

    if not statement.expressions:
        raise DatabaseError("SELECT must list at least one column")
    items: list[SelectItem] = []
    for node in statement.expressions:
        items.extend(_bind_select_item(node, scope))

    where = _bind_where(statement, scope)
    return BoundSelect(scope=scope, items=tuple(items), where=where)


def _bind_from(
    statement: exp.Select, lookup_schema: Callable[[str], TableSchema]
) -> Scope:
    """解析 FROM 里的单张表和可选别名，返回只含这张表的 Scope。"""
    from_clause = statement.args.get("from_")
    if not isinstance(from_clause, exp.From):
        raise DatabaseError("SELECT must have a FROM clause")
    check_arguments(from_clause, {"this"})

    table = from_clause.this
    if not isinstance(table, exp.Table):
        raise DatabaseError("FROM only supports a single table")
    check_arguments(table, {"this", "alias"})
    if not table.name:
        raise DatabaseError("Table name cannot be empty")

    return Scope.of_table(lookup_schema(table.name), _read_table_alias(table))


def _read_table_alias(table: exp.Table) -> str | None:
    """读取表别名，没写别名时返回 None；不支持 AS s(a, b) 这种同时给列改名的写法。"""
    alias_node = table.args.get("alias")
    if alias_node is None:
        return None
    check_arguments(alias_node, {"this"})
    if not alias_node.name:
        raise DatabaseError(f"Invalid table alias: {alias_node}")
    return alias_node.name


def _bind_select_item(node: exp.Expression, scope: Scope) -> list[SelectItem]:
    """绑定 SELECT 列表中的一项：* 和 表名.* 展开成多列，其余各产生一列。"""
    if isinstance(node, exp.Star):
        check_arguments(node, set())
        return _expand_star(scope, None)
    if _is_star_column(node):
        check_arguments(node, {"this", "table"})
        check_arguments(node.this, set())
        return _expand_star(scope, node.table)
    if isinstance(node, exp.Alias):
        return [_bind_aliased_item(node, scope)]
    return [_bind_plain_item(node, scope)]


def _is_star_column(node: exp.Expression) -> bool:
    """判断是不是 表名.* 这种带表名限定的星号。"""
    return isinstance(node, exp.Column) and isinstance(node.this, exp.Star)


def _expand_star(scope: Scope, table_name: str | None) -> list[SelectItem]:
    """把 * 或 表名.* 展开成带表名限定的列引用，输出列名用规范列名。"""
    items: list[SelectItem] = []
    for table, column in scope.expand_star(table_name):
        column_node = exp.Column(
            this=exp.Identifier(this=column.name, quoted=False),
            table=exp.Identifier(this=table.alias, quoted=False),
        )
        items.append(SelectItem(expression=column_node, name=column.name))
    return items


def _bind_aliased_item(node: exp.Alias, scope: Scope) -> SelectItem:
    """绑定 表达式 AS 别名，输出列名就是别名。"""
    check_arguments(node, {"this", "alias"})
    alias_node = node.args.get("alias")
    if not isinstance(alias_node, exp.Identifier) or not alias_node.name:
        raise DatabaseError(f"Invalid column alias: {node}")
    target = node.this
    # * 和 表名.* 要展开成多列，不能整体起别名
    cannot_alias = (
        target is None
        or isinstance(target, (exp.Star, exp.Alias))
        or _is_star_column(target)
    )
    if cannot_alias:
        raise DatabaseError(f"Cannot alias this expression: {node}")

    _validate_columns(target, scope)
    return SelectItem(expression=target, name=alias_node.name)


def _bind_plain_item(node: exp.Expression, scope: Scope) -> SelectItem:
    """绑定没有别名的一列：列引用用表结构里的规范列名，其他表达式用 SQL 文本当列名。"""
    _validate_columns(node, scope)
    if isinstance(node, exp.Column):
        index = scope.resolve_column(node.table, node.name)
        return SelectItem(expression=node, name=scope.column_at(index).name)
    return SelectItem(expression=node, name=node.sql(dialect="sqlite"))


def _validate_columns(expression: exp.Expression, scope: Scope) -> None:
    """校验表达式里引用的每一列都能在 Scope 里解析出来。"""
    for column_node in expression.find_all(exp.Column):
        check_arguments(column_node, {"this", "table"})
        if not isinstance(column_node.this, exp.Identifier):
            raise DatabaseError(f"Unsupported column expression: {column_node}")
        scope.resolve_column(column_node.table, column_node.name)


def _bind_where(statement: exp.Select, scope: Scope) -> exp.Expression | None:
    """提取并校验可选的 WHERE 条件及其列引用。"""
    where_clause = statement.args.get("where")
    if where_clause is None:
        return None
    if not isinstance(where_clause, exp.Where):
        raise DatabaseError(f"Invalid WHERE clause: {where_clause}")
    check_arguments(where_clause, {"this"})
    condition = where_clause.this
    if condition is None:
        raise DatabaseError("WHERE clause cannot be empty")

    _validate_columns(condition, scope)
    return condition
