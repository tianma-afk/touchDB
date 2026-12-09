"""目录与分页表堆存储管理器（Catalog Storage）。

职责：
- 将全库表结构及首页号持久化到 `data_dir/catalog.json`（临时文件 + 原子替换）。
- 为每张表维护独立的 `TableHeap`（`data_dir/<表名>.tdb`）和定容 LRU 缓冲池。
- 借助 UndoJournal 提供事务的 begin / commit / rollback 以及启动时自动崩溃恢复。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.journal import UndoJournal, restore_from_journal
from touchdb.storage.table_heap import TableHeap


@dataclass
class TableEntry:
    """目录中登记的单张表：表结构、首页号及关联表堆。"""

    schema: TableSchema
    first_page_id: int
    heap: TableHeap


class CatalogStorage:
    """统一管理 `catalog.json` 目录、各表 `TableHeap` 与存储层事务。"""

    def __init__(
        self, data_dir: Path | str = "data", pool_size: int = 64, durable: bool = True
    ) -> None:
        if isinstance(pool_size, bool) or not isinstance(pool_size, int) or pool_size < 1:
            raise DatabaseError(f"pool_size must be an integer >= 1, got {pool_size!r}")

        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pool_size = pool_size
        self.durable = durable
        self.catalog_path = self.data_dir / "catalog.json"
        self.recovered_pages = 0
        self._journal = UndoJournal(self.data_dir, durable=durable)
        self._tables: dict[str, TableEntry] = {}
        self._closed = False

        # 启动时先检查遗留回滚日志，若有未提交事务先还原数据文件再打开各表
        if self._journal.journal_path.exists():
            self.recovered_pages = restore_from_journal(self.data_dir, durable=self.durable)
            self._journal.finish()
        if self.catalog_path.exists():
            self._load_catalog()

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError("CatalogStorage is already closed")

    def _table_file_path(self, table_name: str) -> Path:
        return self.data_dir / f"{table_name}.tdb"

    def _load_catalog(self) -> None:
        try:
            with self.catalog_path.open("r", encoding="utf-8") as handle:
                raw_tables = json.load(handle)["tables"]
            for raw in raw_tables:
                columns = tuple(
                    Column(c["name"], DataType[c["data_type"]], c.get("nullable", True))
                    for c in raw["columns"]
                )
                schema = TableSchema(name=raw["name"], columns=columns)
                first_page_id = raw.get("first_page_id", 0)
                key = schema.name.lower()
                if key in self._tables:
                    raise DatabaseError(f"Duplicate table '{schema.name}' in catalog.json")
                heap = TableHeap.open(
                    schema, self._table_file_path(schema.name),
                    first_page_id=first_page_id, pool_size=self.pool_size, journal=self._journal,
                )
                self._tables[key] = TableEntry(schema, first_page_id, heap)
        except Exception as error:
            self.close()
            if isinstance(error, DatabaseError):
                raise
            raise DatabaseError(f"Failed to load catalog '{self.catalog_path}': {error}") from error

    def _save_catalog(self) -> None:
        entries = sorted(self._tables.values(), key=lambda e: e.schema.name.lower())
        payload = {
            "tables": [
                {
                    "name": entry.schema.name,
                    "columns": [
                        {"name": c.name, "data_type": c.data_type.name, "nullable": c.nullable}
                        for c in entry.schema.columns
                    ],
                    "first_page_id": entry.first_page_id,
                }
                for entry in entries
            ]
        }
        temp_file = self.catalog_path.with_suffix(".tmp")
        try:
            with temp_file.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=4)
            temp_file.replace(self.catalog_path)
        except Exception:
            temp_file.unlink(missing_ok=True)
            raise

    def has_table(self, table_name: str) -> bool:
        self._ensure_open()
        return table_name.lower() in self._tables

    def list_tables(self) -> list[str]:
        self._ensure_open()
        return sorted((e.schema.name for e in self._tables.values()), key=str.lower)

    def get_table(self, table_name: str) -> TableEntry:
        self._ensure_open()
        entry = self._tables.get(table_name.lower())
        if entry is None:
            raise DatabaseError(f"Table '{table_name}' does not exist")
        return entry

    def get_heap(self, table_name: str) -> TableHeap:
        return self.get_table(table_name).heap

    def get_schema(self, table_name: str) -> TableSchema:
        return self.get_table(table_name).schema

    def create_table(self, schema: TableSchema) -> TableEntry:
        """创建 `.tdb` 表堆文件并写入目录；事务进行中禁止建表。"""
        self._ensure_open()
        if self.in_transaction:
            raise DatabaseError("Cannot create a table inside a transaction")
        key = schema.name.lower()
        if key in self._tables:
            raise DatabaseError(f"Table '{key}' already exists")

        table_path = self._table_file_path(schema.name)
        table_path.unlink(missing_ok=True)
        heap = TableHeap.create(
            schema, table_path, pool_size=self.pool_size, journal=self._journal
        )
        entry = TableEntry(schema, heap.first_page_id, heap)
        self._tables[key] = entry
        try:
            self._save_catalog()
        except Exception:
            del self._tables[key]
            heap.drop()
            raise
        return entry

    def drop_table(self, table_name: str, if_exists: bool = False) -> bool:
        """移除目录项并删除对应的 `.tdb` 文件；事务进行中禁止删表。"""
        self._ensure_open()
        if self.in_transaction:
            raise DatabaseError("Cannot drop a table inside a transaction")
        key = table_name.lower()
        entry = self._tables.get(key)
        if entry is None:
            if if_exists:
                return False
            raise DatabaseError(f"Table '{table_name}' does not exist")

        del self._tables[key]
        try:
            self._save_catalog()
        except Exception:
            self._tables[key] = entry
            raise
        entry.heap.drop()
        return True

    def flush(self) -> None:
        self._ensure_open()
        for entry in self._tables.values():
            entry.heap.flush()

    @property
    def in_transaction(self) -> bool:
        return self._journal.is_active

    def begin_transaction(self) -> None:
        """开启事务：先把已有脏页落盘，再创建回滚日志。"""
        self._ensure_open()
        if self.in_transaction:
            raise DatabaseError("A transaction is already active")
        self.flush()
        self._journal.begin()

    def commit_transaction(self) -> None:
        """提交事务：备份脏页旧镜像 -> 日志落盘 -> 脏页写盘并 fsync -> 删日志（提交点）。"""
        self._ensure_open()
        if not self.in_transaction:
            raise DatabaseError("No active transaction")

        heaps = [entry.heap for entry in self._tables.values()]
        try:
            for heap in heaps:
                heap.journal_dirty_pages()
            self._journal.make_durable()
            for heap in heaps:
                heap.flush()
            if self.durable:
                for heap in heaps:
                    heap.disk_manager.sync()
        except Exception as error:
            self.rollback_transaction()
            raise DatabaseError(f"Commit failed and was rolled back: {error}") from error

        try:
            self._journal.finish()
        except DatabaseError:
            self.close()
            raise

    def rollback_transaction(self) -> None:
        """回滚事务：丢弃内存脏页 -> 按日志还原数据文件 -> 重载各表堆 -> 删日志。"""
        self._ensure_open()
        if not self.in_transaction:
            raise DatabaseError("No active transaction")

        heaps = [entry.heap for entry in self._tables.values()]
        for heap in heaps:
            heap.buffer_pool.discard_all_pages()
        self._journal.make_durable()
        restore_from_journal(self.data_dir, durable=self.durable)
        for heap in heaps:
            heap.reload()
        self._journal.finish()

    def close(self) -> None:
        """关闭所有表堆句柄；若有未提交事务则先自动回滚。"""
        if self._closed:
            return
        if self.in_transaction:
            self.rollback_transaction()
        try:
            for entry in self._tables.values():
                entry.heap.close()
        finally:
            self._tables.clear()
            self._closed = True
            self._journal.close()

    def stats(self) -> dict[str, Any]:
        """汇总各表的缓冲池与磁盘统计信息。"""
        self._ensure_open()
        per_table = {
            entry.schema.name: entry.heap.stats()
            for entry in sorted(self._tables.values(), key=lambda e: e.schema.name.lower())
        }
        bp_list = [info["buffer_pool"] for info in per_table.values()]
        disk_list = [info["disk"] for info in per_table.values()]
        hits = sum(int(s["hit_count"]) for s in bp_list)
        misses = sum(int(s["miss_count"]) for s in bp_list)
        return {
            "table_count": len(self._tables),
            "pool_size": self.pool_size,
            "cached_pages": sum(int(s["cached_pages"]) for s in bp_list),
            "pinned_pages": sum(int(s["pinned_pages"]) for s in bp_list),
            "dirty_pages": sum(int(s["dirty_pages"]) for s in bp_list),
            "hit_count": hits,
            "miss_count": misses,
            "hit_rate": hits / (hits + misses) if (hits + misses) else 0.0,
            "evict_count": sum(int(s["evict_count"]) for s in bp_list),
            "flush_count": sum(int(s["flush_count"]) for s in bp_list),
            "file_size_bytes": sum(int(s["file_size_bytes"]) for s in disk_list),
            "total_pages": sum(int(s["total_pages"]) for s in disk_list),
            "free_pages": sum(int(s["free_pages"]) for s in disk_list),
            "active_pages": sum(int(s["active_pages"]) for s in disk_list),
            "read_count": sum(int(s["read_count"]) for s in disk_list),
            "write_count": sum(int(s["write_count"]) for s in disk_list),
            "alloc_count": sum(int(s["alloc_count"]) for s in disk_list),
            "dealloc_count": sum(int(s["dealloc_count"]) for s in disk_list),
            "tables": per_table,
        }

    def __enter__(self) -> CatalogStorage:
        self._ensure_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
