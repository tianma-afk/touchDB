"""目录存储管理器的定义"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from touchdb.catalog import Column, DataType, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.table_heap import TableHeap


@dataclass
class TableEntry:
    """目录项：记录一张表的表结构及其对应的表堆。"""

    schema: TableSchema
    heap: TableHeap


class CatalogStorage:
    """目录存储管理器：统一管理 catalog.json 目录文件与各表的表堆。"""

    def __init__(self, data_dir: Path | str = "data") -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)  # 确保数据目录存在
        self.catalog_path = self.data_dir / "catalog.json"
        self.tables: dict[str, TableEntry] = {}  # 小写表名 -> TableEntry
        self.closed = False

        if self.catalog_path.exists():
            self.load_catalog()

    def require_open(self) -> None:
        """检查目录存储管理器是否处于打开状态"""
        if self.closed:
            raise DatabaseError("目录存储管理器已关闭")

    def table_file_path(self, table_name: str) -> Path:
        """返回指定表对应的 .tdb 文件路径"""
        return self.data_dir / f"{table_name}.tdb"

    def load_catalog(self) -> None:
        """从 catalog.json 加载所有表结构并打开对应的表堆文件"""
        try:
            with self.catalog_path.open("r", encoding="utf-8") as handle:
                raw_tables = json.load(handle)["tables"]
            for raw in raw_tables:
                columns = tuple(
                    Column(col["name"], DataType[col["data_type"]], col.get("nullable", True))
                    for col in raw["columns"]
                )
                schema = TableSchema(name=raw["name"], columns=columns)
                key = schema.name.lower()
                if key in self.tables:
                    raise DatabaseError(f"catalog.json 中存在重复的表名 '{schema.name}'")
                heap = TableHeap.load_from_file(schema, self.table_file_path(schema.name))
                self.tables[key] = TableEntry(schema, heap)
        except Exception as error:
            self.close()
            if isinstance(error, DatabaseError):
                raise
            raise DatabaseError(f"加载目录文件 '{self.catalog_path}' 失败: {error}") from error

    def save_catalog(self) -> None:
        """将当前所有表结构写入 catalog.json（先写临时文件再原子替换）"""
        entries = sorted(self.tables.values(), key=lambda entry: entry.schema.name.lower())
        payload = {
            "tables": [
                {
                    "name": entry.schema.name,
                    "columns": [
                        {"name": col.name, "data_type": col.data_type.name, "nullable": col.nullable}
                        for col in entry.schema.columns
                    ],
                }
                for entry in entries
            ]
        }
        temp_file = self.catalog_path.with_suffix(".tmp")
        try:
            with temp_file.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=4)
            temp_file.replace(self.catalog_path)  # 原子替换，防止写一半损坏原目录
        except Exception:
            temp_file.unlink(missing_ok=True)
            raise

    def has_table(self, table_name: str) -> bool:
        """判断指定表是否存在（不区分大小写）"""
        self.require_open()
        return table_name.lower() in self.tables

    def list_tables(self) -> list[str]:
        """按字母序返回所有表名"""
        self.require_open()
        return sorted((entry.schema.name for entry in self.tables.values()), key=str.lower)

    def get_table(self, table_name: str) -> TableEntry:
        """获取指定表的目录项"""
        self.require_open()
        entry = self.tables.get(table_name.lower())
        if entry is None:
            raise DatabaseError(f"表 '{table_name}' 不存在")
        return entry

    def get_heap(self, table_name: str) -> TableHeap:
        """获取指定表的表堆"""
        return self.get_table(table_name).heap

    def get_schema(self, table_name: str) -> TableSchema:
        """获取指定表的表结构"""
        return self.get_table(table_name).schema

    def create_table(self, schema: TableSchema) -> TableEntry:
        """创建新表：新建表堆文件并写入 catalog.json"""
        self.require_open()
        key = schema.name.lower()
        if key in self.tables:
            raise DatabaseError(f"表 '{key}' 已存在")

        table_path = self.table_file_path(schema.name)
        table_path.unlink(missing_ok=True)
        heap = TableHeap.create(schema, table_path)
        entry = TableEntry(schema, heap)
        self.tables[key] = entry
        try:
            self.save_catalog()
        except Exception:
            del self.tables[key]
            heap.delete_file()
            raise
        return entry

    def drop_table(self, table_name: str, if_exists: bool = False) -> bool:
        """删除表：从目录移除并删除对应的 .tdb 文件"""
        self.require_open()
        key = table_name.lower()
        entry = self.tables.get(key)
        if entry is None:
            if if_exists:
                return False
            raise DatabaseError(f"表 '{table_name}' 不存在")

        del self.tables[key]
        try:
            self.save_catalog()
        except Exception:
            self.tables[key] = entry
            raise
        entry.heap.delete_file()
        return True

    def close(self) -> None:
        """关闭所有表的表堆文件"""
        if self.closed:
            return
        try:
            for entry in self.tables.values():
                entry.heap.close()
        finally:
            self.tables.clear()
            self.closed = True

    def __enter__(self) -> CatalogStorage:
        self.require_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
