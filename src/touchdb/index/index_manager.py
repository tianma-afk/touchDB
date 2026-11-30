"""索引管理器（Index Manager）。

- 只把索引定义保存到 `data_dir / "indexes.json"`，B+ 树本身不落盘。
- 启动时按定义扫描表堆重建 B+ 树，所以崩溃恢复只需要保证表堆正确。
- 表数据变化时，调用方通过 `add_row` / `remove_row` 同步维护索引。
"""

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
    """一个已建好的索引：定义、索引列在表中的下标，以及存放数据的 B+ 树。"""

    definition: IndexDefinition
    column_index: int
    tree: BPlusTree


def _insert_into_index(index: TableIndex, row: Row, rid: RID) -> None:
    """把一行的索引列值连同 RID 放进单个索引；失败时错误信息里带上索引名。"""
    try:
        index.tree.insert(row[index.column_index], rid)
    except DatabaseError as error:
        raise DatabaseError(f"Index '{index.definition.name}': {error}") from error


class IndexManager:
    """管理全库索引：创建、删除、查找，并在表数据变化时同步维护 B+ 树。"""

    def __init__(self, storage: CatalogStorage, order: int = 32) -> None:
        self._storage = storage
        self._order = order
        self._definitions_path = storage.data_dir / "indexes.json"
        # 键是小写索引名：索引名不区分大小写，且全库唯一
        self._indexes: dict[str, TableIndex] = {}
        self._load_indexes()

    def _read_definitions(self) -> list[IndexDefinition]:
        """读取 indexes.json 里的全部索引定义，文件格式不对时统一报 DatabaseError。"""
        try:
            with self._definitions_path.open("r", encoding="utf-8") as handle:
                raw_entries = json.load(handle)["indexes"]
            return [
                IndexDefinition(
                    entry["name"], entry["table"], entry["column"], entry["unique"]
                )
                for entry in raw_entries
            ]
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise DatabaseError(
                f"Failed to read index file '{self._definitions_path}': {error!r}"
            ) from error

    def _save_definitions(self) -> None:
        """把全部索引定义写入 indexes.json：先写 .tmp 临时文件，再原子替换。"""
        payload = {
            "indexes": [
                {
                    "name": definition.name,
                    "table": definition.table_name,
                    "column": definition.column_name,
                    "unique": definition.unique,
                }
                for definition in self.list_definitions()
            ]
        }
        temp_file = self._definitions_path.with_suffix(".tmp")
        try:
            with temp_file.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=4)
            temp_file.replace(self._definitions_path)
        except Exception:
            temp_file.unlink(missing_ok=True)
            raise

    def _load_indexes(self) -> None:
        """读取 indexes.json 并重建全部索引；所属表已被删除的孤立定义直接丢弃。"""
        if not self._definitions_path.exists():
            return

        definitions = self._read_definitions()
        for definition in definitions:
            if self._storage.has_table(definition.table_name):
                self._indexes[definition.name.lower()] = self._build_index(definition)
        if len(self._indexes) < len(definitions):
            self._save_definitions()

    def _build_index(self, definition: IndexDefinition) -> TableIndex:
        """校验表和列存在，扫描表堆建出一个新索引；失败时不影响已有索引。"""
        schema = self._storage.get_schema(definition.table_name)
        column_index = schema.column_index(definition.column_name)
        tree = BPlusTree(order=self._order, unique=definition.unique)
        index = TableIndex(definition, column_index, tree)
        self._fill_tree(index)
        return index

    def _fill_tree(self, index: TableIndex) -> None:
        """扫描表堆，把每一行的索引列值连同 RID 放进树里。"""
        heap = self._storage.get_heap(index.definition.table_name)
        for rid, row in heap.iter_rows_with_rid():
            _insert_into_index(index, row, rid)

    def _sorted_indexes(self) -> list[TableIndex]:
        """按索引名排序返回全部索引（字典的键就是小写索引名）。"""
        return [self._indexes[key] for key in sorted(self._indexes)]

    def _remove_indexes(self, indexes: list[TableIndex]) -> None:
        """移除若干索引并保存定义文件；保存失败时恢复原状再抛错。"""
        for index in indexes:
            del self._indexes[index.definition.name.lower()]
        try:
            self._save_definitions()
        except Exception:
            for index in indexes:
                self._indexes[index.definition.name.lower()] = index
            raise

    def create_index(self, definition: IndexDefinition) -> TableIndex:
        """创建索引：校验名字、表和列，扫描表堆建树，再登记并保存定义。"""
        key = definition.name.lower()
        if key in self._indexes:
            raise DatabaseError(f"Index '{definition.name}' already exists")

        # 树完整建好之后才登记，唯一键重复等错误发生时不会留下半成品
        index = self._build_index(definition)
        self._indexes[key] = index
        try:
            self._save_definitions()
        except Exception:
            del self._indexes[key]
            raise
        return index

    def drop_index(self, name: str, if_exists: bool = False) -> bool:
        """删除指定索引并保存定义；索引不存在时，if_exists 为真返回 False，否则报错。"""
        if if_exists and name.lower() not in self._indexes:
            return False
        self._remove_indexes([self.get_index(name)])
        return True

    def drop_table_indexes(self, table_name: str) -> None:
        """删除某张表上的全部索引（删表时调用）。"""
        indexes = self.indexes_of_table(table_name)
        if indexes:
            self._remove_indexes(indexes)

    def get_index(self, name: str) -> TableIndex:
        """按索引名（不区分大小写）获取索引，不存在时报错。"""
        index = self._indexes.get(name.lower())
        if index is None:
            raise DatabaseError(f"Index '{name}' does not exist")
        return index

    def indexes_of_table(self, table_name: str) -> list[TableIndex]:
        """返回某张表上的全部索引（按索引名排序），没有索引时返回空列表。"""
        table_key = table_name.lower()
        return [
            index
            for index in self._sorted_indexes()
            if index.definition.table_name.lower() == table_key
        ]

    def find_index_on_column(
        self, table_name: str, column_name: str
    ) -> TableIndex | None:
        """查找建在指定列上的索引，没有则返回 None；同一列有多个索引时取名字靠前的。"""
        column_key = column_name.lower()
        for index in self.indexes_of_table(table_name):
            if index.definition.column_name.lower() == column_key:
                return index
        return None

    def list_definitions(self) -> list[IndexDefinition]:
        """按索引名排序返回全部索引定义。"""
        return [index.definition for index in self._sorted_indexes()]

    def add_row(self, table_name: str, row: Row, rid: RID) -> None:
        """把新行加入该表的全部索引；任何一个索引失败时先撤销已加入的条目再抛错。"""
        added_indexes: list[TableIndex] = []
        try:
            for index in self.indexes_of_table(table_name):
                _insert_into_index(index, row, rid)
                added_indexes.append(index)
        except Exception:
            for index in added_indexes:
                index.tree.delete(row[index.column_index], rid)
            raise

    def remove_row(self, table_name: str, row: Row, rid: RID) -> None:
        """从该表的全部索引中删除这一行的条目；条目不存在时直接忽略。"""
        for index in self.indexes_of_table(table_name):
            index.tree.delete(row[index.column_index], rid)

    def rebuild_table(self, table_name: str) -> None:
        """清空该表的全部索引并按表堆当前数据重建，用于事务回滚或出错后的兜底。"""
        for index in self.indexes_of_table(table_name):
            index.tree.clear()
            self._fill_tree(index)

    def stats(self) -> list[dict[str, Any]]:
        """汇总每个索引的名字、表、列、是否唯一、树高度和条目数。"""
        summaries: list[dict[str, Any]] = []
        for index in self._sorted_indexes():
            tree_stats = index.tree.stats()
            summaries.append(
                {
                    "name": index.definition.name,
                    "table": index.definition.table_name,
                    "column": index.definition.column_name,
                    "unique": index.definition.unique,
                    "height": tree_stats["height"],
                    "entry_count": tree_stats["entry_count"],
                }
            )
        return summaries
