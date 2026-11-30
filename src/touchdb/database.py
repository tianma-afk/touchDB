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
    bind_insert,
    bind_select,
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
        if isinstance(statement, exp.Insert):
            return self._execute_insert(statement)
        if isinstance(statement, exp.Select):
            return self._execute_select(statement)

        raise DatabaseError(f"不支持的 SQL 语句类型: {type(statement).__name__}")

    def _execute_create(self, statement: exp.Create) -> QueryResult:
        schema = bind_create_table(statement)
        self.storage.create_table(schema)
        return QueryResult(message=f"Created table '{schema.name}'.")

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

        pipeline: Iterable[Row] = Scan(table_data.rows)
        if bound.where is not None:
            predicate = compile_expression(bound.where, table_data.schema)
            pipeline = Filter(source=pipeline, predicate=predicate)
        projected = Project(source=pipeline, indices=bound.column_indices)
        rows = list(projected)

        return QueryResult(columns=bound.column_names, rows=rows)

    def close(self) -> None:
        """关闭数据库实例并释放资源（预留生命周期钩子）。"""
        return None

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
