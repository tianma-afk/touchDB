"""Database engine coordinating parsing, binding, storage, and execution."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from sqlglot import exp

from touchdb.catalog import Row
from touchdb.errors import DatabaseError
from touchdb.execution import Filter, Project, Scan
from touchdb.execution.expressions import compile_expression
from touchdb.parser import parse_sql
from touchdb.planner import (
    bind_create_table,
    bind_describe,
    bind_drop_table,
    bind_insert,
    bind_select,
    bind_show_tables,
    extract_table_name,
)
from touchdb.storage import TableStorage


@dataclass(frozen=True)
class QueryResult:
    """单条 SQL 语句的执行结果。"""

    columns: tuple[str, ...] = ()
    rows: list[Row] = field(default_factory=list)
    message: str = ""
    affected_rows: int = 0


class Database:
    """TouchDB 数据库执行入口，串联 SQL 解析、绑定、存储与算子流水线。"""

    def __init__(self, data_dir: Path | str = "data") -> None:
        self.storage = TableStorage(data_dir)

    def execute(self, sql: str) -> QueryResult:
        """解析并执行单条 SQL 语句，返回结构化结果。"""
        statement = parse_sql(sql)

        if isinstance(statement, exp.Create):
            return self._execute_create(statement)
        if isinstance(statement, exp.Drop):
            return self._execute_drop(statement)
        if isinstance(statement, (exp.Show, exp.Command)):
            return self._execute_show(statement)
        if isinstance(statement, exp.Describe):
            return self._execute_describe(statement)
        if isinstance(statement, exp.Insert):
            return self._execute_insert(statement)
        if isinstance(statement, exp.Select):
            return self._execute_select(statement)

        raise DatabaseError(f"不支持的 SQL 语句类型: {type(statement).__name__}")

    def _execute_create(self, statement: exp.Create) -> QueryResult:
        schema, if_not_exists = bind_create_table(statement)
        if if_not_exists and self.storage.has_table(schema.name):
            existing = self.storage.get_table(schema.name)
            return QueryResult(
                message=f"Table '{existing.schema.name}' already exists; skipped."
            )
        self.storage.create_table(schema)
        return QueryResult(message=f"Created table '{schema.name}'.")

    def _execute_drop(self, statement: exp.Drop) -> QueryResult:
        bound = bind_drop_table(statement)
        dropped = self.storage.drop_table(
            bound.table_name, if_exists=bound.if_exists
        )
        if dropped:
            return QueryResult(message=f"Dropped table '{bound.table_name}'.")
        return QueryResult(
            message=f"Table '{bound.table_name}' does not exist; skipped."
        )

    def _execute_show(self, statement: exp.Show | exp.Command) -> QueryResult:
        bind_show_tables(statement)
        rows: list[Row] = [(name,) for name in self.storage.list_tables()]
        return QueryResult(columns=("table_name",), rows=rows)

    def _execute_describe(self, statement: exp.Describe) -> QueryResult:
        bound = bind_describe(statement)
        table_data = self.storage.get_table(bound.table_name)
        rows: list[Row] = [
            (column.name, column.data_type.value, column.nullable)
            for column in table_data.schema.columns
        ]
        return QueryResult(
            columns=("column", "type", "nullable"),
            rows=rows,
        )

    def _execute_insert(self, statement: exp.Insert) -> QueryResult:
        table_name = extract_table_name(statement)
        table_data = self.storage.get_table(table_name)
        bound = bind_insert(statement, table_data.schema)

        # 写盘失败时回滚本次追加的内存行，避免内存状态与持久化文件不一致
        previous_count = len(table_data.rows)
        table_data.rows.extend(bound.rows)
        try:
            self.storage.save_table(table_data)
        except Exception:
            del table_data.rows[previous_count:]
            raise

        inserted_count = len(bound.rows)
        return QueryResult(
            message=f"Inserted {inserted_count} row(s) into '{bound.table_name}'.",
            affected_rows=inserted_count,
        )

    def _execute_select(self, statement: exp.Select) -> QueryResult:
        table_name = extract_table_name(statement)
        table_data = self.storage.get_table(table_name)
        bound = bind_select(statement, table_data.schema)

        evaluators = tuple(
            compile_expression(expr, table_data.schema)
            for expr in bound.expressions
        )

        pipeline: Iterable[Row] = Scan(table_data.rows)
        if bound.where is not None:
            predicate = compile_expression(bound.where, table_data.schema)
            pipeline = Filter(source=pipeline, predicate=predicate)
        projected = Project(source=pipeline, evaluators=evaluators)
        rows = list(projected)

        return QueryResult(columns=bound.column_names, rows=rows)

    def close(self) -> None:
        """关闭数据库实例并释放资源（预留生命周期钩子）。"""
        return None

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
