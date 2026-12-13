"""DDL 与 DML 语句绑定的定义"""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import Column, DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError
from touchdb.parser import check_arguments

TYPE_MAP = {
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
    """DROP TABLE 语句绑定结果"""

    table_name: str
    if_exists: bool = False


@dataclass(frozen=True)
class BoundDescribe:
    """DESCRIBE 语句绑定结果"""

    table_name: str


@dataclass(frozen=True)
class BoundInsert:
    """INSERT 语句绑定结果"""

    table_name: str
    rows: list[Row]


@dataclass(frozen=True)
class BoundUpdate:
    """UPDATE 语句绑定结果"""

    table_name: str
    assignments: list[tuple[int, exp.Expression]]
    where: exp.Expression | None


@dataclass(frozen=True)
class BoundDelete:
    """DELETE 语句绑定结果"""

    table_name: str
    where: exp.Expression | None


def extract_table_name(statement: exp.Expression) -> str:
    """从 SQL 语句中提取并校验目标表名"""
    target = statement.this
    if isinstance(statement, exp.Create):
        # CREATE TABLE students (id INT, age INT)
        table = target.this if isinstance(target, exp.Schema) else None
    elif isinstance(statement, exp.Insert):
        # INSERT INTO students (id, age) VALUES (1, 20)
        # INSERT INTO students VALUES (1, 20)
        table = target.this if isinstance(target, exp.Schema) else target
    elif isinstance(statement, (exp.Drop, exp.Describe, exp.Update, exp.Delete)):
        # DROP TABLE students;
        # DESCRIBE students;
        # UPDATE students SET age = 20 WHERE id = 1;
        # DELETE FROM students WHERE id = 1;
        table = target
    else:
        raise DatabaseError(f"不支持的 SQL 语句类型: {type(statement).__name__}")

    if not isinstance(table, exp.Table):
        raise DatabaseError("必须提供有效的目标表名")
    check_arguments(table, {"this"})
    if not table.name:
        raise DatabaseError("表名不能为空")
    return table.name


def check_table_matches(statement: exp.Expression, schema: TableSchema) -> None:
    """检查语句中的目标表名与给定表结构是否一致"""
    # 校验 SQL 语句中的目标表名与表结构是否匹配，避免内部调用出错
    table_name = extract_table_name(statement)
    if table_name.lower() != schema.name.lower():
        raise DatabaseError(f"目标表 '{table_name}' 与表结构 '{schema.name}' 不匹配")


def parse_number(raw: str) -> int | float:
    """将数字字符串解析为 int 或 float"""
    for converter in (int, float):
        try:
            return converter(raw)
        except ValueError:
            continue
    raise DatabaseError(f"无效的数字字面量: {raw}")


def parse_insert_literal(node: exp.Expression) -> Value:
    """将 INSERT VALUES 中的常量节点转换为 Python 值"""
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        if node.is_number:
            return parse_number(node.this)
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
        return -parse_number(node.this.this)
    if isinstance(node, exp.Boolean):
        return node.this if isinstance(node.this, bool) else str(node.this).lower() == "true"
    if isinstance(node, exp.Null):
        return None
    raise DatabaseError(f"INSERT VALUES 仅支持字面量常量，不支持: {node}")


def resolve_column(node: exp.Column, schema: TableSchema) -> tuple[int, str]:
    """校验单表列引用并返回列下标与规范列名"""
    check_arguments(node, {"this", "table"})
    if not isinstance(node.this, exp.Identifier):
        raise DatabaseError(f"不支持的列表达式: {node}")
    if node.table and node.table.lower() != schema.name.lower():
        raise DatabaseError(f"列引用中的表名 '{node.table}' 与目标表 '{schema.name}' 不匹配")
    col_index = schema.column_index(node.name)
    return col_index, schema.columns[col_index].name


def validate_columns(expression: exp.Expression, schema: TableSchema) -> None:
    """校验表达式中的所有列引用是否存在于目标表中"""
    for col_node in expression.find_all(exp.Column):
        resolve_column(col_node, schema)


def bind_where(statement: exp.Expression, schema: TableSchema) -> exp.Expression | None:
    """提取并校验可选的 WHERE 条件表达式"""
    where_clause = statement.args.get("where")
    if where_clause is None:
        return None
    if not isinstance(where_clause, exp.Where) or where_clause.this is None:
        raise DatabaseError(f"无效的 WHERE 子句: {where_clause}")
    check_arguments(where_clause, {"this"})
    validate_columns(where_clause.this, schema)
    return where_clause.this


def bind_create_table(statement: exp.Create) -> tuple[TableSchema, bool]:
    """绑定 CREATE TABLE 语句，返回表结构与 IF NOT EXISTS 标志"""
    # CREATE OR REPLACE TABLE t (id INT) 多出"replace"   不支持
    # CREATE TABLE IF NOT EXISTS t (id INT)              支持
    check_arguments(statement, {"this", "kind", "exists"})
    if statement.args.get("kind") != "TABLE":
        raise DatabaseError("仅支持 CREATE TABLE 语句")

    schema_node = statement.this
    if not isinstance(schema_node, exp.Schema):
        raise DatabaseError("缺少表结构定义")
    check_arguments(schema_node, {"this", "expressions"})
    table_name = extract_table_name(statement)

    columns: list[Column] = []
    for col_definition in schema_node.expressions:
        if not isinstance(col_definition, exp.ColumnDef):
            raise DatabaseError("不支持的表定义元素")
        check_arguments(col_definition, {"this", "kind", "constraints"})

        name = col_definition.name
        kind = col_definition.args.get("kind")
        if not isinstance(kind, exp.DataType) or kind.this not in TYPE_MAP:
            raise DatabaseError(f"列 '{name}' 的数据类型不受支持: {kind}")

        nullable = True
        for constraint in col_definition.args.get("constraints") or []:
            if isinstance(constraint.kind, exp.NotNullColumnConstraint):
                nullable = False
            else:
                raise DatabaseError(f"列 '{name}' 包含不支持的约束")
        columns.append(Column(name=name, data_type=TYPE_MAP[kind.this], nullable=nullable))

    if_not_exists = bool(statement.args.get("exists"))
    return TableSchema(name=table_name, columns=tuple(columns)), if_not_exists


def bind_drop_table(statement: exp.Drop) -> BoundDropTable:
    """绑定 DROP TABLE 语句"""
    check_arguments(statement, {"this", "kind", "exists"})
    if statement.args.get("kind") != "TABLE":
        raise DatabaseError("仅支持 DROP TABLE 语句")
    return BoundDropTable(
        table_name=extract_table_name(statement),
        if_exists=bool(statement.args.get("exists")),
    )


def bind_describe(statement: exp.Describe) -> BoundDescribe:
    """绑定 DESCRIBE 语句"""
    check_arguments(statement, {"this"})
    return BoundDescribe(table_name=extract_table_name(statement))


def bind_show_tables(statement: exp.Expression) -> None:
    """校验 SHOW TABLES 语句"""
    if isinstance(statement, exp.Show):
        check_arguments(statement, {"this"})
        if isinstance(statement.this, str) and statement.this.strip().upper() == "TABLES":
            return
    elif isinstance(statement, exp.Command):
        check_arguments(statement, {"this", "expression"})
        target = statement.expression
        if (
            isinstance(statement.this, str)
            and statement.this.strip().upper() == "SHOW"
            and isinstance(target, exp.Literal)
            and target.is_string
            and target.this.strip().upper() == "TABLES"
        ):
            return
    raise DatabaseError(f"不支持的 SHOW 语句: {statement}")


def bind_insert(statement: exp.Insert, schema: TableSchema) -> BoundInsert:
    """绑定 INSERT INTO ... VALUES 语句，按表结构对齐并校验每行字面量"""
    check_arguments(statement, {"this", "expression"})
    check_table_matches(statement, schema)

    # 解析目标列顺序：未指定列名时按建表顺序插入全部列
    if isinstance(statement.this, exp.Schema):
        check_arguments(statement.this, {"this", "expressions"})
        col_nodes = statement.this.expressions
        if not col_nodes:
            raise DatabaseError("INSERT 指定的列列表不能为空")
        target_indices: list[int] = []
        for col_node in col_nodes:
            if not isinstance(col_node, exp.Identifier):
                raise DatabaseError(f"无效的列名: {col_node}")
            col_index = schema.column_index(col_node.name)
            if col_index in target_indices:
                raise DatabaseError(f"INSERT 中存在重复的列名: '{col_node.name}'")
            target_indices.append(col_index)
    else:
        target_indices = list(range(len(schema.columns)))

    values_node = statement.expression
    if not isinstance(values_node, exp.Values) or not values_node.expressions:
        raise DatabaseError("INSERT 目前只支持非空 VALUES 形式")
    check_arguments(values_node, {"expressions"})

    rows: list[Row] = []
    for tuple_node in values_node.expressions:
        if not isinstance(tuple_node, exp.Tuple):
            raise DatabaseError(f"无效的 VALUES 行表达式: {tuple_node}")
        check_arguments(tuple_node, {"expressions"})
        if len(tuple_node.expressions) != len(target_indices):
            raise DatabaseError(
                f"VALUES 列数 ({len(tuple_node.expressions)}) 与目标列数 ({len(target_indices)}) 不匹配"
            )
        row_values: list[Value] = [None] * len(schema.columns)
        for col_index, val_node in zip(target_indices, tuple_node.expressions):
            row_values[col_index] = parse_insert_literal(val_node)
        for column, value in zip(schema.columns, row_values):
            column.validate(value)
        rows.append(tuple(row_values))

    return BoundInsert(table_name=schema.name, rows=rows)


def bind_update(statement: exp.Update, schema: TableSchema) -> BoundUpdate:
    """绑定单表 UPDATE 语句，校验 SET 赋值与可选 WHERE 条件"""
    check_arguments(statement, {"this", "expressions", "where"})
    check_table_matches(statement, schema)
    if not statement.expressions:
        raise DatabaseError("UPDATE 语句必须指定至少一个 SET 赋值")

    assignments: list[tuple[int, exp.Expression]] = []
    seen_columns: set[int] = set()
    for assign in statement.expressions:
        if not isinstance(assign, exp.EQ) or not isinstance(assign.this, exp.Column) or assign.expression is None:
            raise DatabaseError(f"无效的 UPDATE 赋值表达式: {assign}")
        check_arguments(assign, {"this", "expression"})
        col_index, col_name = resolve_column(assign.this, schema)
        if col_index in seen_columns:
            raise DatabaseError(f"UPDATE 中存在重复的赋值列: '{col_name}'")
        seen_columns.add(col_index)
        validate_columns(assign.expression, schema)
        assignments.append((col_index, assign.expression))

    return BoundUpdate(
        table_name=schema.name,
        assignments=assignments,
        where=bind_where(statement, schema),
    )


def bind_delete(statement: exp.Delete, schema: TableSchema) -> BoundDelete:
    """绑定单表 DELETE 语句及可选 WHERE 条件"""
    check_arguments(statement, {"this", "where"})
    check_table_matches(statement, schema)
    return BoundDelete(table_name=schema.name, where=bind_where(statement, schema))
