"""Database engine coordinating parsing, binding, storage, and execution."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from sqlglot import exp

from touchdb.catalog import Row
from touchdb.errors import DatabaseError
from touchdb.execution import Filter, Project, Scan
from touchdb.execution.expressions import compile_expression, truth
from touchdb.parser import parse_sql
from touchdb.planner import (
    bind_create_table,
    bind_delete,
    bind_describe,
    bind_drop_table,
    bind_insert,
    bind_select,
    bind_show_tables,
    bind_update,
    extract_table_name,
)
from touchdb.storage import CatalogStorage, RID, encode_row
from touchdb.storage.slotted_page import MAX_RECORD_SIZE


@dataclass(frozen=True)
class QueryResult:
    """单条 SQL 语句的执行结果。"""

    columns: tuple[str, ...] = ()
    rows: list[Row] = field(default_factory=list)
    message: str = ""
    affected_rows: int = 0


class Database:
    """TouchDB 数据库执行入口，串联 SQL 解析、绑定、存储与算子流水线。"""

    def __init__(self, data_dir: Path | str = "data", pool_size: int = 64) -> None:
        self.storage = CatalogStorage(data_dir, pool_size=pool_size)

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
        if isinstance(statement, exp.Update):
            return self._execute_update(statement)
        if isinstance(statement, exp.Delete):
            return self._execute_delete(statement)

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
        schema = self.storage.get_schema(bound.table_name)
        rows: list[Row] = [
            (column.name, column.data_type.value, column.nullable)
            for column in schema.columns
        ]
        return QueryResult(
            columns=("column", "type", "nullable"),
            rows=rows,
        )

    def _execute_insert(self, statement: exp.Insert) -> QueryResult:
        table_name = extract_table_name(statement)
        table_entry = self.storage.get_table(table_name)
        table_heap = table_entry.heap
        bound = bind_insert(statement, table_entry.schema)

        # 逐行插入并记录 RID；若中途报错（如单行超页上限或刷盘异常），删除本批已插入记录回滚
        inserted_rids: list[RID] = []
        try:
            for row in bound.rows:
                inserted_rids.append(table_heap.insert_row(row))
            table_heap.flush()
        except Exception:
            for rid in reversed(inserted_rids):
                try:
                    table_heap.delete_row(rid)
                except Exception:
                    pass
            try:
                table_heap.flush()
            except Exception:
                pass
            raise

        inserted_count = len(bound.rows)
        return QueryResult(
            message=f"Inserted {inserted_count} row(s) into '{bound.table_name}'.",
            affected_rows=inserted_count,
        )

    def _execute_select(self, statement: exp.Select) -> QueryResult:
        table_name = extract_table_name(statement)
        table_entry = self.storage.get_table(table_name)
        bound = bind_select(statement, table_entry.schema)

        evaluators = tuple(
            compile_expression(expr, table_entry.schema)
            for expr in bound.expressions
        )

        pipeline: Iterable[Row] = Scan(table_entry.heap.iter_rows())
        if bound.where is not None:
            predicate = compile_expression(bound.where, table_entry.schema)
            pipeline = Filter(source=pipeline, predicate=predicate)
        projected = Project(source=pipeline, evaluators=evaluators)
        rows = list(projected)

        return QueryResult(columns=bound.column_names, rows=rows)

    def _execute_update(self, statement: exp.Update) -> QueryResult:
        table_name = extract_table_name(statement)
        table_entry = self.storage.get_table(table_name)
        schema = table_entry.schema
        table_heap = table_entry.heap
        bound = bind_update(statement, schema)

        assignment_evaluators = [
            (col_index, compile_expression(expr, schema))
            for col_index, expr in bound.assignments
        ]
        predicate = (
            compile_expression(bound.where, schema)
            if bound.where is not None
            else None
        )

        # 先扫描并预校验全部命中行的列约束与二进制编码长度，再修改表堆，避免中途报错或 Halloween Problem
        planned_updates: list[tuple[RID, Row, Row]] = []
        for rid, row in table_heap.iter_rows_with_rid():
            if predicate is not None and truth(predicate(row)) is not True:
                continue

            updated_values = list(row)
            for col_index, evaluator in assignment_evaluators:
                new_val = evaluator(row)
                schema.columns[col_index].validate(new_val)
                updated_values[col_index] = new_val
            new_row = tuple(updated_values)
            encoded = encode_row(schema, new_row)
            if len(encoded) > MAX_RECORD_SIZE:
                raise DatabaseError(
                    f"Record size {len(encoded)} exceeds max page record size {MAX_RECORD_SIZE}"
                )
            planned_updates.append((rid, row, new_row))

        if planned_updates:
            applied: list[tuple[RID, RID, Row]] = []
            try:
                for old_rid, old_row, new_row in planned_updates:
                    new_rid = table_heap.update_row(old_rid, new_row)
                    applied.append((old_rid, new_rid, old_row))
                table_heap.flush()
            except Exception:
                for old_rid, new_rid, old_row in reversed(applied):
                    try:
                        if new_rid == old_rid:
                            table_heap.update_row(old_rid, old_row)
                        else:
                            table_heap.delete_row(new_rid)
                            table_heap.insert_row(old_row)
                    except Exception:
                        pass
                try:
                    table_heap.flush()
                except Exception:
                    pass
                raise
        updated_count = len(planned_updates)

        return QueryResult(
            message=f"Updated {updated_count} row(s) in '{bound.table_name}'.",
            affected_rows=updated_count,
        )

    def _execute_delete(self, statement: exp.Delete) -> QueryResult:
        table_name = extract_table_name(statement)
        table_entry = self.storage.get_table(table_name)
        schema = table_entry.schema
        table_heap = table_entry.heap
        bound = bind_delete(statement, schema)

        predicate = (
            compile_expression(bound.where, schema)
            if bound.where is not None
            else None
        )

        # 先收集命中的 (RID, 原行)，确保 WHERE 表达式求值出错时不删除任何记录
        targets: list[tuple[RID, Row]] = []
        for rid, row in table_heap.iter_rows_with_rid():
            if predicate is None or truth(predicate(row)) is True:
                targets.append((rid, row))

        if targets:
            deleted_rows: list[Row] = []
            try:
                for rid, row in targets:
                    if table_heap.delete_row(rid):
                        deleted_rows.append(row)
                table_heap.flush()
            except Exception:
                for old_row in deleted_rows:
                    try:
                        table_heap.insert_row(old_row)
                    except Exception:
                        pass
                try:
                    table_heap.flush()
                except Exception:
                    pass
                raise
        deleted_count = len(targets)

        return QueryResult(
            message=f"Deleted {deleted_count} row(s) from '{bound.table_name}'.",
            affected_rows=deleted_count,
        )

    def close(self) -> None:
        """关闭数据库实例并释放底层表堆与磁盘文件句柄。"""
        self.storage.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
