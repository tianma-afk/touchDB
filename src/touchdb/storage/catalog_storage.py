"""目录与分页表堆存储管理器

职责：
- 将整个数据库的表结构存储到 data_dir/catalog.json
- 将每张表独立存储到 TableHeap  (data_dir/<表名>.tdb)
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.table_heap import TableHeap


@dataclass
class TableEntry:
    """目录中登记的单张表：表结构及关联表堆。"""

    schema: TableSchema
    heap: TableHeap


class CatalogStorage:
    """统一管理 catalog.json 目录与各表 TableHeap """

    def __init__(self, data_dir: Path | str = "data", pool_size: int = 64) -> None:
        if isinstance(pool_size, bool) or not isinstance(pool_size, int) or pool_size < 1:
            raise DatabaseError(f"缓冲池大小 pool_size 必须是 >= 1 的整数，收到 {pool_size!r}")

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
            raise DatabaseError("目录存储管理器已关闭")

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
                key = schema.name.lower()
                if key in self._tables:
                    raise DatabaseError(f"catalog.json 中存在重复的表名 '{schema.name}'")
                heap = TableHeap.open(
                    schema, self._table_file_path(schema.name), pool_size=self.pool_size
                )
                self._tables[key] = TableEntry(schema, heap)
        except Exception as error:
            self.close()
            if isinstance(error, DatabaseError):
                raise
            raise DatabaseError(f"加载目录文件 '{self.catalog_path}' 失败: {error}") from error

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
            raise DatabaseError(f"表 '{table_name}' 不存在")
        return entry

    def get_heap(self, table_name: str) -> TableHeap:
        return self.get_table(table_name).heap

    def get_schema(self, table_name: str) -> TableSchema:
        return self.get_table(table_name).schema

    def create_table(self, schema: TableSchema) -> TableEntry:
        """创建 `.tdb` 表堆文件并写入目录。"""
        self._ensure_open()
        key = schema.name.lower()
        if key in self._tables:
            raise DatabaseError(f"表 '{key}' 已存在")

        table_path = self._table_file_path(schema.name)
        table_path.unlink(missing_ok=True)
        heap = TableHeap.create(schema, table_path, pool_size=self.pool_size)
        entry = TableEntry(schema, heap)
        self._tables[key] = entry
        try:
            self._save_catalog()
        except Exception:
            del self._tables[key]
            heap.drop()
            raise
        return entry

    def drop_table(self, table_name: str, if_exists: bool = False) -> bool:
        """移除目录项并删除对应的 `.tdb` 文件。"""
        self._ensure_open()
        key = table_name.lower()
        entry = self._tables.get(key)
        if entry is None:
            if if_exists:
                return False
            raise DatabaseError(f"表 '{table_name}' 不存在")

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

    def close(self) -> None:
        """关闭所有表堆句柄。"""
        if self._closed:
            return
        try:
            for entry in self._tables.values():
                entry.heap.close()
        finally:
            self._tables.clear()
            self._closed = True

    def __enter__(self) -> CatalogStorage:
        self._ensure_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
