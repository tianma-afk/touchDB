"""目录与分页表堆存储管理器（Catalog Storage）。

替代早期基于整表 JSON 读写的 `TableStorage`：
- 将所有表的结构定义与首页号 `first_page_id` 持久化至 `data_dir / "catalog.json"`，
  写入时采用 `.tmp` 临时文件 + `replace()` 原子替换。
- 每张表的数据独立存储在 `data_dir / f"{schema.name}.tdb"` 分页堆文件中，
  由各自的 `TableHeap` 与定容 `BufferPoolManager` 管理。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.table_heap import TableHeap


@dataclass
class TableEntry:
    """目录中登记的单张表元数据及关联的表堆实例。"""

    schema: TableSchema
    first_page_id: int
    heap: TableHeap


class CatalogStorage:
    """统一管理 `catalog.json` 元数据目录与各表对应的 `TableHeap` 实例。"""

    def __init__(self, data_dir: Path | str = "data", pool_size: int = 64) -> None:
        if isinstance(pool_size, bool) or not isinstance(pool_size, int) or pool_size < 1:
            raise DatabaseError(
                f"pool_size must be an integer >= 1, got {pool_size!r}"
            )

        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pool_size = pool_size
        self.catalog_path = self.data_dir / "catalog.json"
        self._tables: dict[str, TableEntry] = {}
        self._closed = False

        if self.catalog_path.exists():
            self._load_catalog()

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError("CatalogStorage is already closed")

    def _table_file_path(self, table_name: str) -> Path:
        return self.data_dir / f"{table_name}.tdb"

    def _serialize_schema(self, schema: TableSchema) -> dict[str, Any]:
        return {
            "name": schema.name,
            "columns": [
                {
                    "name": col.name,
                    "data_type": col.data_type.name,
                    "nullable": col.nullable,
                }
                for col in schema.columns
            ],
        }

    def _deserialize_entry(self, raw_entry: Any) -> tuple[TableSchema, int]:
        if not isinstance(raw_entry, dict):
            raise DatabaseError("Corrupted catalog.json: table entry must be an object")

        raw_columns = raw_entry.get("columns")
        if not isinstance(raw_columns, list):
            raise DatabaseError("Corrupted catalog.json: 'columns' must be a list")

        columns: list[Column] = []
        for raw_col in raw_columns:
            if not isinstance(raw_col, dict):
                raise DatabaseError("Corrupted catalog.json: column must be an object")
            col_name = raw_col.get("name")
            raw_type = raw_col.get("data_type")
            nullable = raw_col.get("nullable", True)
            if not isinstance(col_name, str) or not isinstance(raw_type, str):
                raise DatabaseError("Corrupted catalog.json: invalid column definition")
            if not isinstance(nullable, bool):
                raise DatabaseError("Corrupted catalog.json: 'nullable' must be boolean")
            try:
                data_type = DataType[raw_type]
            except KeyError as error:
                raise DatabaseError(
                    f"Corrupted catalog.json: unsupported data_type '{raw_type}'"
                ) from error
            columns.append(Column(name=col_name, data_type=data_type, nullable=nullable))

        table_name = raw_entry.get("name")
        if not isinstance(table_name, str):
            raise DatabaseError("Corrupted catalog.json: table 'name' must be a string")

        first_page_id = raw_entry.get("first_page_id", 0)
        if (
            isinstance(first_page_id, bool)
            or not isinstance(first_page_id, int)
            or first_page_id < 0
        ):
            raise DatabaseError(
                f"Corrupted catalog.json: invalid first_page_id {first_page_id!r}"
            )

        schema = TableSchema(name=table_name, columns=tuple(columns))
        return schema, first_page_id

    def _load_catalog(self) -> None:
        try:
            with self.catalog_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as error:
            raise DatabaseError(
                f"Failed to read catalog '{self.catalog_path}': {error}"
            ) from error

        if not isinstance(data, dict) or not isinstance(data.get("tables"), list):
            raise DatabaseError(
                f"Corrupted catalog '{self.catalog_path}': expected object with 'tables' list"
            )

        # 启动恢复中途若任一表堆打开失败，必须清理已打开的句柄防止文件锁泄漏
        try:
            for raw_entry in data["tables"]:
                schema, first_page_id = self._deserialize_entry(raw_entry)
                key = schema.name.lower()
                if key in self._tables:
                    raise DatabaseError(
                        f"Corrupted catalog.json: duplicate table '{schema.name}'"
                    )
                heap = TableHeap.open(
                    schema=schema,
                    file_path=self._table_file_path(schema.name),
                    first_page_id=first_page_id,
                    pool_size=self.pool_size,
                )
                self._tables[key] = TableEntry(
                    schema=schema,
                    first_page_id=first_page_id,
                    heap=heap,
                )
        except Exception as error:
            self.close()
            if isinstance(error, DatabaseError):
                raise
            raise DatabaseError(
                f"Failed to load catalog '{self.catalog_path}': {error}"
            ) from error

    def _save_catalog(self) -> None:
        entries = sorted(self._tables.values(), key=lambda entry: entry.schema.name.lower())
        payload = {
            "tables": [
                {
                    **self._serialize_schema(entry.schema),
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
        """检查指定表是否存在（不区分大小写）。"""
        self._ensure_open()
        return table_name.lower() in self._tables

    def list_tables(self) -> list[str]:
        """按小写表名稳定排序返回所有已建表的规范名称列表。"""
        self._ensure_open()
        return sorted(
            (entry.schema.name for entry in self._tables.values()),
            key=str.lower,
        )

    def get_table(self, table_name: str) -> TableEntry:
        """获取表目录项（含 `schema`、`first_page_id` 与 `heap`）。"""
        self._ensure_open()
        entry = self._tables.get(table_name.lower())
        if entry is None:
            raise DatabaseError(f"Table '{table_name}' does not exist")
        return entry

    def get_heap(self, table_name: str) -> TableHeap:
        """直接返回指定表的 `TableHeap` 实例。"""
        return self.get_table(table_name).heap

    def get_schema(self, table_name: str) -> TableSchema:
        """直接返回指定表的 `TableSchema` 定义。"""
        return self.get_table(table_name).schema

    def create_table(self, schema: TableSchema) -> TableEntry:
        """创建新表对应的 `.tdb` 堆文件并持久化目录条目。"""
        self._ensure_open()
        key = schema.name.lower()
        if key in self._tables:
            raise DatabaseError(f"Table '{key}' already exists")

        table_path = self._table_file_path(schema.name)
        table_path.unlink(missing_ok=True)
        heap = TableHeap.create(
            schema=schema,
            file_path=table_path,
            pool_size=self.pool_size,
        )
        entry = TableEntry(
            schema=schema,
            first_page_id=heap.first_page_id,
            heap=heap,
        )
        self._tables[key] = entry
        try:
            self._save_catalog()
        except Exception:
            del self._tables[key]
            heap.drop()
            raise
        return entry

    def drop_table(self, table_name: str, if_exists: bool = False) -> bool:
        """删除指定表：移除目录项、原子更新 `catalog.json` 并删除 `.tdb` 文件。"""
        self._ensure_open()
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
        """将所有表的缓冲池脏页刷写至磁盘。"""
        self._ensure_open()
        for entry in self._tables.values():
            entry.heap.flush()

    def close(self) -> None:
        """幂等关闭所有已打开的 `TableHeap` 并释放底层文件句柄。"""
        if self._closed:
            return

        first_error: Exception | None = None
        try:
            for entry in self._tables.values():
                try:
                    entry.heap.close()
                except Exception as error:
                    if first_error is None:
                        first_error = error
        finally:
            self._tables.clear()
            self._closed = True

        if first_error is not None:
            raise first_error

    def stats(self) -> dict[str, Any]:
        """汇总所有表的缓冲池命中/淘汰情况与磁盘页读写统计。"""
        self._ensure_open()
        total_cached = 0
        total_pinned = 0
        total_dirty = 0
        total_hits = 0
        total_misses = 0
        total_evicts = 0
        total_flushes = 0
        total_file_bytes = 0
        total_pages = 0
        total_free_pages = 0
        total_active_pages = 0
        total_reads = 0
        total_writes = 0
        total_allocs = 0
        total_deallocs = 0
        per_table: dict[str, dict[str, Any]] = {}

        for entry in sorted(
            self._tables.values(), key=lambda item: item.schema.name.lower()
        ):
            bp_stats = entry.heap.buffer_pool.stats()
            disk_stats = entry.heap.disk_manager.stats()
            total_cached += int(bp_stats["cached_pages"])
            total_pinned += int(bp_stats["pinned_pages"])
            total_dirty += int(bp_stats["dirty_pages"])
            total_hits += int(bp_stats["hit_count"])
            total_misses += int(bp_stats["miss_count"])
            total_evicts += int(bp_stats["evict_count"])
            total_flushes += int(bp_stats["flush_count"])
            total_file_bytes += disk_stats["file_size_bytes"]
            total_pages += disk_stats["total_pages"]
            total_free_pages += disk_stats["free_pages"]
            total_active_pages += disk_stats["active_pages"]
            total_reads += disk_stats["read_count"]
            total_writes += disk_stats["write_count"]
            total_allocs += disk_stats["alloc_count"]
            total_deallocs += disk_stats["dealloc_count"]
            per_table[entry.schema.name] = {
                "first_page_id": entry.first_page_id,
                "tail_page_id": entry.heap.tail_page_id,
                "buffer_pool": bp_stats,
                "disk": disk_stats,
            }

        total_accesses = total_hits + total_misses
        hit_rate = total_hits / total_accesses if total_accesses > 0 else 0.0
        return {
            "table_count": len(self._tables),
            "pool_size": self.pool_size,
            "cached_pages": total_cached,
            "pinned_pages": total_pinned,
            "dirty_pages": total_dirty,
            "hit_count": total_hits,
            "miss_count": total_misses,
            "hit_rate": hit_rate,
            "evict_count": total_evicts,
            "flush_count": total_flushes,
            "file_size_bytes": total_file_bytes,
            "total_pages": total_pages,
            "free_pages": total_free_pages,
            "active_pages": total_active_pages,
            "read_count": total_reads,
            "write_count": total_writes,
            "alloc_count": total_allocs,
            "dealloc_count": total_deallocs,
            "tables": per_table,
        }

    def __enter__(self) -> CatalogStorage:
        self._ensure_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
