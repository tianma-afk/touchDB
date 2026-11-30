from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import Column, DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError
from touchdb.parser import check_arguments


_TYPE_MAP = {
    exp.DataType.Type.INT: DataType.INTEGER,
    exp.DataType.Type.BIGINT: DataType.INTEGER,
    exp.DataType.Type.SMALLINT: DataType.INTEGER,
    exp.DataType.Type.TINYINT: DataType.INTEGER,
    exp.DataType.Type.MEDIUMINT: DataType.INTEGER,
    exp.DataType.Type.FLOAT: DataType.REAL,
    exp.DataType.Type.DOUBLE: DataType.REAL,
    exp.DataType.Type.TEXT: DataType.TEXT,
    exp.DataType.Type.VARCHAR: DataType.TEXT,
    exp.DataType.Type.CHAR: DataType.TEXT,
    exp.DataType.Type.BOOLEAN: DataType.BOOLEAN,
}


@dataclass(frozen=True)
class BoundDropTable:
    """绑定并校验完成后的 DROP TABLE 执行计划。"""

    table_name: str
    if_exists: bool = False


@dataclass(frozen=True)
class BoundDescribe:
    """绑定并校验完成后的 DESCRIBE 执行计划。"""

    table_name: str


@dataclass(frozen=True)
class BoundInsert:
    """绑定并校验完成后的 INSERT 执行计划。"""

    table_name: str
    rows: list[Row]


@dataclass(frozen=True)
class BoundSelect:
    """绑定并校验完成后的单表 SELECT 执行计划。"""

    table_name: str
    expressions: tuple[exp.Expression, ...]
    column_names: tuple[str, ...]
    where: exp.Expression | None


@dataclass(frozen=True)
class BoundUpdate:
    """绑定并校验完成后的单表 UPDATE 执行计划。"""

    table_name: str
    assignments: list[tuple[int, exp.Expression]]
    where: exp.Expression | None


@dataclass(frozen=True)
class BoundDelete:
    """绑定并校验完成后的单表 DELETE 执行计划。"""

    table_name: str
    where: exp.Expression | None


def _extract_table_node(statement: exp.Expression) -> exp.Table:
    """从建表、删表、查看结构、插入、更新、删除或查询语句中提取并校验目标表节点。"""
    if isinstance(statement, exp.Create):
        schema = statement.this
        if not isinstance(schema, exp.Schema) or not isinstance(schema.this, exp.Table):
            raise DatabaseError("必须提供有效的建表目标表名")
        table = schema.this
    elif isinstance(statement, (exp.Drop, exp.Describe)):
        if not isinstance(statement.this, exp.Table):
            raise DatabaseError("必须提供有效的目标表名")
        table = statement.this
    elif isinstance(statement, exp.Insert):
        target = statement.this
        if isinstance(target, exp.Table):
            table = target
        elif isinstance(target, exp.Schema) and isinstance(target.this, exp.Table):
            table = target.this
        else:
            raise DatabaseError("必须提供有效的插入目标表名")
    elif isinstance(statement, (exp.Update, exp.Delete)):
        if not isinstance(statement.this, exp.Table):
            raise DatabaseError("必须提供有效的目标表名")
        table = statement.this
    elif isinstance(statement, exp.Select):
        from_clause = statement.args.get("from_")
        if not isinstance(from_clause, exp.From):
            raise DatabaseError("SELECT 语句必须包含 FROM 子句")
        check_arguments(from_clause, {"this"})
        if not isinstance(from_clause.this, exp.Table):
            raise DatabaseError("FROM 子句只支持单张数据表")
        table = from_clause.this
    else:
        raise DatabaseError(f"不支持的 SQL 语句类型: {type(statement).__name__}")

    check_arguments(table, {"this"})
    if not table.name:
        raise DatabaseError("表名不能为空")
    return table


def extract_table_name(statement: exp.Expression) -> str:
    """从支持表操作的 SQL 语句中提取目标表名。"""
    return _extract_table_node(statement).name


def _parse_numeric_literal(node: exp.Literal) -> int | float:
    """将 SQLGlot 数字字面量解析为 int 或 float。"""
    try:
        return int(node.this)
    except ValueError:
        try:
            return float(node.this)
        except ValueError as error:
            raise DatabaseError(f"无效的数字字面量: {node.this}") from error


def _parse_insert_literal(node: exp.Expression) -> Value:
    """将 INSERT VALUES 中的常量节点转换为 Python 值。"""
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        if node.is_number:
            return _parse_numeric_literal(node)
        raise DatabaseError(f"不支持的字面量: {node}")

    if isinstance(node, exp.Neg):
        inner = node.this
        if isinstance(inner, exp.Literal) and inner.is_number:
            return -_parse_numeric_literal(inner)
        raise DatabaseError(f"INSERT VALUES 不支持对该表达式取负: {node}")

    if isinstance(node, exp.Boolean):
        if isinstance(node.this, bool):
            return node.this
        return str(node.this).lower() == "true"

    if isinstance(node, exp.Null):
        return None

    raise DatabaseError(f"INSERT VALUES 仅支持字面量常量，不支持: {node}")


def _resolve_column(node: exp.Column, schema: TableSchema) -> tuple[int, str]:
    """校验单表列引用并返回列下标与表结构中的规范列名。"""
    check_arguments(node, {"this", "table"})
    if not isinstance(node.this, exp.Identifier):
        raise DatabaseError(f"不支持的列表达式: {node}")
    if node.table and node.table.lower() != schema.name.lower():
        raise DatabaseError(
            f"列引用中的表名 '{node.table}' 与目标表 '{schema.name}' 不匹配"
        )
    index = schema.column_index(node.name)
    return index, schema.columns[index].name


def _validate_expression_columns(expr: exp.Expression, schema: TableSchema) -> None:
    """校验表达式中引用的全部列均属于当前表且存在。"""
    for column_node in expr.find_all(exp.Column):
        _resolve_column(column_node, schema)


def _bind_where(statement: exp.Expression, schema: TableSchema) -> exp.Expression | None:
    """提取并校验可选的 WHERE 子句及其列引用。"""
    where_clause = statement.args.get("where")
    if where_clause is None:
        return None
    if not isinstance(where_clause, exp.Where):
        raise DatabaseError(f"无效的 WHERE 子句: {where_clause}")
    check_arguments(where_clause, {"this"})
    where_expr = where_clause.this
    if where_expr is None:
        raise DatabaseError("WHERE 子句不能为空")
    _validate_expression_columns(where_expr, schema)
    return where_expr


def bind_create_table(statement: exp.Create) -> tuple[TableSchema, bool]:
    """校验并绑定 CREATE TABLE 语句，返回表结构定义与是否启用 IF NOT EXISTS。"""
    check_arguments(statement, {"this", "kind", "exists"})
    if statement.args.get("kind") != "TABLE":
        raise DatabaseError("Only CREATE TABLE is supported")

    schema = statement.this
    if not isinstance(schema, exp.Schema):
        raise DatabaseError("Table definition is required")
    check_arguments(schema, {"this", "expressions"})

    table = schema.this
    if not isinstance(table, exp.Table):
        raise DatabaseError("Invalid table name")
    check_arguments(table, {"this"})
    if not table.name:
        raise DatabaseError("表名不能为空")

    columns: list[Column] = []
    for definition in schema.expressions:
        if not isinstance(definition, exp.ColumnDef):
            raise DatabaseError("Unsupported table element")
        check_arguments(definition, {"this", "kind", "constraints"})

        name = definition.name
        kind = definition.args.get("kind")
        if not isinstance(kind, exp.DataType):
            raise DatabaseError(
                f"Column '{name}' must declare a data type"
            )

        try:
            data_type = _TYPE_MAP[kind.this]
        except KeyError as error:
            raise DatabaseError(
                f"Unsupported data type for column '{name}': {kind.this}"
            ) from error

        nullable = True
        for constraint in definition.args.get("constraints") or []:
            if isinstance(constraint.kind, exp.NotNullColumnConstraint):
                nullable = False
            else:
                raise DatabaseError(
                    f"Unsupported constraint on column '{name}'"
                )

        columns.append(
            Column(name=name, data_type=data_type, nullable=nullable)
        )

    if_not_exists = bool(statement.args.get("exists"))
    return TableSchema(name=table.name, columns=tuple(columns)), if_not_exists


def bind_drop_table(statement: exp.Drop) -> BoundDropTable:
    """校验并绑定 DROP TABLE [IF EXISTS] 语句。"""
    check_arguments(statement, {"this", "kind", "exists"})
    if statement.args.get("kind") != "TABLE":
        raise DatabaseError("Only DROP TABLE is supported")

    table = _extract_table_node(statement)
    if_exists = bool(statement.args.get("exists"))
    return BoundDropTable(table_name=table.name, if_exists=if_exists)


def bind_describe(statement: exp.Describe) -> BoundDescribe:
    """校验并绑定 DESCRIBE / DESC <table> 语句。"""
    check_arguments(statement, {"this"})
    table = _extract_table_node(statement)
    return BoundDescribe(table_name=table.name)


def bind_show_tables(statement: exp.Expression) -> None:
    """校验 SHOW TABLES 语句（兼容 SQLGlot 的 Command 与 Show 节点）。"""
    if isinstance(statement, exp.Show):
        check_arguments(statement, {"this"})
        if isinstance(statement.this, str) and statement.this.strip().upper() == "TABLES":
            return
        raise DatabaseError(f"不支持的 SHOW 语句: {statement}")

    if isinstance(statement, exp.Command):
        check_arguments(statement, {"this", "expression"})
        command_name = statement.this
        target = statement.expression
        if (
            isinstance(command_name, str)
            and command_name.strip().upper() == "SHOW"
            and isinstance(target, exp.Literal)
            and target.is_string
            and target.this.strip().upper() == "TABLES"
        ):
            return
        raise DatabaseError(f"不支持的命令: {statement}")

    raise DatabaseError(f"不支持的 SHOW 语句类型: {type(statement).__name__}")


def bind_insert(statement: exp.Insert, schema: TableSchema) -> BoundInsert:
    """校验并绑定 INSERT INTO ... VALUES 语句，返回待插入的行数据。"""
    check_arguments(statement, {"this", "expression"})
    table = _extract_table_node(statement)
    if table.name.lower() != schema.name.lower():
        raise DatabaseError(
            f"INSERT 目标表 '{table.name}' 与表结构 '{schema.name}' 不匹配"
        )

    # 解析目标列顺序：未指定列名时按表定义顺序插入全部列
    if isinstance(statement.this, exp.Schema):
        check_arguments(statement.this, {"this", "expressions"})
        column_nodes = statement.this.expressions
        if not column_nodes:
            raise DatabaseError("INSERT 指定的列列表不能为空")
        target_indices: list[int] = []
        seen_indices: set[int] = set()
        for column_node in column_nodes:
            if not isinstance(column_node, exp.Identifier):
                raise DatabaseError(f"无效的列名: {column_node}")
            col_index = schema.column_index(column_node.name)
            if col_index in seen_indices:
                raise DatabaseError(f"INSERT 中存在重复的列名: '{column_node.name}'")
            seen_indices.add(col_index)
            target_indices.append(col_index)
    else:
        target_indices = list(range(len(schema.columns)))

    values_node = statement.expression
    if not isinstance(values_node, exp.Values):
        raise DatabaseError("INSERT 目前只支持 VALUES 形式")
    check_arguments(values_node, {"expressions"})
    if not values_node.expressions:
        raise DatabaseError("INSERT VALUES 不能为空")

    rows: list[Row] = []
    for tuple_node in values_node.expressions:
        if not isinstance(tuple_node, exp.Tuple):
            raise DatabaseError(f"无效的 VALUES 行表达式: {tuple_node}")
        check_arguments(tuple_node, {"expressions"})
        if len(tuple_node.expressions) != len(target_indices):
            raise DatabaseError(
                f"VALUES 列数 ({len(tuple_node.expressions)}) 与目标列数 ({len(target_indices)}) 不匹配"
            )

        # 未指定的列先填充为 None，随后统一由 Column.validate 校验类型与非空约束
        row_values: list[Value] = [None] * len(schema.columns)
        for col_index, value_node in zip(target_indices, tuple_node.expressions):
            row_values[col_index] = _parse_insert_literal(value_node)

        for column, value in zip(schema.columns, row_values):
            column.validate(value)
        rows.append(tuple(row_values))

    return BoundInsert(table_name=schema.name, rows=rows)


def bind_select(statement: exp.Select, schema: TableSchema) -> BoundSelect:
    """校验并绑定单表 SELECT 语句，解析投影列与可选 WHERE 条件。"""
    check_arguments(statement, {"expressions", "from_", "where"})
    table = _extract_table_node(statement)
    if table.name.lower() != schema.name.lower():
        raise DatabaseError(
            f"SELECT 查询表 '{table.name}' 与表结构 '{schema.name}' 不匹配"
        )

    if not statement.expressions:
        raise DatabaseError("SELECT 语句必须指定查询列")

    expressions: list[exp.Expression] = []
    column_names: list[str] = []
    for expr_node in statement.expressions:
        if isinstance(expr_node, exp.Star):
            check_arguments(expr_node, set())
            for column in schema.columns:
                expressions.append(
                    exp.Column(this=exp.Identifier(this=column.name, quoted=False))
                )
                column_names.append(column.name)
            continue

        if isinstance(expr_node, exp.Alias):
            check_arguments(expr_node, {"this", "alias"})
            alias_node = expr_node.args.get("alias")
            if not isinstance(alias_node, exp.Identifier) or not alias_node.name:
                raise DatabaseError(f"无效的列别名: {expr_node}")
            target_expr = expr_node.this
            if target_expr is None or isinstance(target_expr, (exp.Star, exp.Alias)):
                raise DatabaseError(f"不支持对该表达式使用别名: {expr_node}")
            output_name = alias_node.name
        else:
            target_expr = expr_node
            if isinstance(target_expr, exp.Column):
                _, output_name = _resolve_column(target_expr, schema)
            else:
                output_name = target_expr.sql(dialect="sqlite")

        _validate_expression_columns(target_expr, schema)

        expressions.append(target_expr)
        column_names.append(output_name)

    where_expr = _bind_where(statement, schema)

    return BoundSelect(
        table_name=schema.name,
        expressions=tuple(expressions),
        column_names=tuple(column_names),
        where=where_expr,
    )


def bind_update(statement: exp.Update, schema: TableSchema) -> BoundUpdate:
    """校验并绑定单表 UPDATE 语句，检查赋值目标列、右值列引用与可选 WHERE 条件。"""
    check_arguments(statement, {"this", "expressions", "where"})
    table = _extract_table_node(statement)
    if table.name.lower() != schema.name.lower():
        raise DatabaseError(
            f"UPDATE 目标表 '{table.name}' 与表结构 '{schema.name}' 不匹配"
        )

    if not statement.expressions:
        raise DatabaseError("UPDATE 语句必须指定至少一个 SET 赋值")

    assignments: list[tuple[int, exp.Expression]] = []
    seen_indices: set[int] = set()
    for assign_node in statement.expressions:
        if not isinstance(assign_node, exp.EQ):
            raise DatabaseError(f"无效的 UPDATE 赋值表达式: {assign_node}")
        check_arguments(assign_node, {"this", "expression"})
        target_node = assign_node.this
        if not isinstance(target_node, exp.Column):
            raise DatabaseError(f"UPDATE 赋值目标必须是列名: {target_node}")

        col_index, col_name = _resolve_column(target_node, schema)
        if col_index in seen_indices:
            raise DatabaseError(f"UPDATE 中存在重复的赋值列: '{col_name}'")
        seen_indices.add(col_index)

        value_expr = assign_node.expression
        if value_expr is None:
            raise DatabaseError(f"UPDATE 赋值表达式缺少右值: {assign_node}")
        _validate_expression_columns(value_expr, schema)
        assignments.append((col_index, value_expr))

    where_expr = _bind_where(statement, schema)
    return BoundUpdate(table_name=schema.name, assignments=assignments, where=where_expr)


def bind_delete(statement: exp.Delete, schema: TableSchema) -> BoundDelete:
    """校验并绑定单表 DELETE 语句，支持全表删除或带 WHERE 条件删除。"""
    check_arguments(statement, {"this", "where"})
    table = _extract_table_node(statement)
    if table.name.lower() != schema.name.lower():
        raise DatabaseError(
            f"DELETE 目标表 '{table.name}' 与表结构 '{schema.name}' 不匹配"
        )

    where_expr = _bind_where(statement, schema)
    return BoundDelete(table_name=schema.name, where=where_expr)
