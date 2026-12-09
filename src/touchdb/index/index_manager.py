"""索引管理器，用于管理 B+ 树索引的创建、删除、查询以及表数据变更时的同步维护。"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from touchdb.catalog import IndexDefinition, Row
from touchdb.errors import DatabaseError
from touchdb.index.bplus_tree import BPlusTree
from touchdb.storage import CatalogStorage, RID


@dataclass
class TableIndex:
    """单个索引实例：元数据定义、索引列下标与底层 B+ 树。"""

    definition: IndexDefinition
    column_index: int
    tree: BPlusTree


def _insert_row(index: TableIndex, row: Row, rid: RID) -> None:
    try:
        index.tree.insert(row[index.column_index], rid)
    except DatabaseError as error:
        raise DatabaseError(f"Index '{index.definition.name}': {error}") from error


class IndexManager:
    """管理全库索引：创建、删除、查询以及表数据变更时的同步维护。"""

    def __init__(self, storage: CatalogStorage, order: int = 32) -> None:
        self._storage = storage
        self._order = order
        self._path = storage.data_dir / "indexes.json"
        self._indexes: dict[str, TableIndex] = {}  # 小写索引名 -> TableIndex
        self._load_indexes()

    def _load_indexes(self) -> None:
        """读取 indexes.json 并扫表重建所有索引；表已被删的索引自动清理。"""
        if not self._path.exists():
            return
        try:
            with self._path.open("r", encoding="utf-8") as handle:
                entries = json.load(handle)["indexes"]
            definitions = [
                IndexDefinition(e["name"], e["table"], e["column"], e["unique"])
                for e in entries
            ]
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise DatabaseError(f"Failed to read '{self._path}': {error}") from error

        for definition in definitions:
            if self._storage.has_table(definition.table_name):
                self._indexes[definition.name.lower()] = self._build_index(definition)
        if len(self._indexes) < len(definitions):
            self._save_definitions()

    def _save_definitions(self) -> None:
        """原子写回 indexes.json（先写 .tmp 再 replace）。"""
        payload = {
            "indexes": [
                {
                    "name": d.name,
                    "table": d.table_name,
                    "column": d.column_name,
                    "unique": d.unique,
                }
                for d in self.list_definitions()
            ]
        }
        temp_file = self._path.with_suffix(".tmp")
        try:
            with temp_file.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=4)
            temp_file.replace(self._path)
        except Exception:
            temp_file.unlink(missing_ok=True)
            raise

    def _build_index(self, definition: IndexDefinition) -> TableIndex:
        """根据索引定义，扫描表中的现有数据，建立一棵新的 B+ 树索引"""
        schema = self._storage.get_schema(definition.table_name)
        col_idx = schema.column_index(definition.column_name)
        index = TableIndex(definition, col_idx, BPlusTree(self._order, definition.unique))
        for rid, row in self._storage.get_heap(definition.table_name).iter_rows_with_rid():
            _insert_row(index, row, rid)
        return index

    def create_index(self, definition: IndexDefinition) -> TableIndex:
        """创建索引：先完整建树，再登记并保存定义（unique冲突时不会留下半成品）。"""
        key = definition.name.lower()
        if key in self._indexes:
            raise DatabaseError(f"Index '{definition.name}' already exists")
        index = self._build_index(definition)
        self._indexes[key] = index
        try:
            self._save_definitions()
        except Exception:
            del self._indexes[key]
            raise
        return index

    def drop_index(self, name: str, if_exists: bool = False) -> bool:
        """删除单个索引并持久化定义。"""
        key = name.lower()
        if key not in self._indexes:
            if if_exists:
                return False
            raise DatabaseError(f"Index '{name}' does not exist")
        removed = self._indexes.pop(key)
        try:
            self._save_definitions()
        except Exception:
            self._indexes[key] = removed
            raise
        return True

    def drop_table_indexes(self, table_name: str) -> None:
        """删除某张表上的全部索引（删表时调用）。"""
        targets = self.indexes_of_table(table_name)
        if not targets:
            return
        for idx in targets:
            del self._indexes[idx.definition.name.lower()]
        try:
            self._save_definitions()
        except Exception:
            for idx in targets:
                self._indexes[idx.definition.name.lower()] = idx
            raise

    def get_index(self, name: str) -> TableIndex:
        index = self._indexes.get(name.lower())
        if index is None:
            raise DatabaseError(f"Index '{name}' does not exist")
        return index

    def indexes_of_table(self, table_name: str) -> list[TableIndex]:
        """按索引名排序返回某张表的全部索引。"""
        table_key = table_name.lower()
        result = []
        for k in sorted(self._indexes):
            index = self._indexes[k]
            if index.definition.table_name.lower() == table_key:
                result.append(index)
        return result

    def find_index_on_column(self, table_name: str, column_name: str) -> TableIndex | None:
        """查找指定列上的索引（多索引时取索引名靠前的）。"""
        # 在同一个列上完全重复的索引定义是允许的，但是没有什么作用，还浪费空间。
        col_key = column_name.lower()
        for index in self.indexes_of_table(table_name):
            if index.definition.column_name.lower() == col_key:
                return index
        return None

    def list_definitions(self) -> list[IndexDefinition]:
        return [self._indexes[k].definition for k in sorted(self._indexes)]

    def add_row(self, table_name: str, row: Row, rid: RID) -> None:
        """向表的所有索引加入一行；任一索引失败时撤销已加入条目再抛错。"""
        added: list[TableIndex] = []
        try:
            for index in self.indexes_of_table(table_name):
                _insert_row(index, row, rid)
                added.append(index)
        except Exception:
            for index in added:
                index.tree.delete(row[index.column_index], rid)
            raise

    def remove_row(self, table_name: str, row: Row, rid: RID) -> None:
        """从表的所有索引中删除指定行的条目。"""
        for index in self.indexes_of_table(table_name):
            index.tree.delete(row[index.column_index], rid)

    def rebuild_table(self, table_name: str) -> None:
        """清空并按表堆当前数据重建该表全部索引（用于事务回滚兜底）。"""
        heap = self._storage.get_heap(table_name)
        rows_with_rid = list(heap.iter_rows_with_rid())
        for index in self.indexes_of_table(table_name):
            index.tree.clear()
            for rid, row in rows_with_rid:
                _insert_row(index, row, rid)

    def stats(self) -> list[dict[str, Any]]:
        """返回每个索引的简要信息（名称、表、列、唯一性、高度、条目数）。"""
        return [
            {
                "name": idx.definition.name,
                "table": idx.definition.table_name,
                "column": idx.definition.column_name,
                "unique": idx.definition.unique,
                "height": idx.tree.height,
                "entry_count": idx.tree.size,
            }
            for idx in (self._indexes[k] for k in sorted(self._indexes))
        ]
