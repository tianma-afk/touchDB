"""分页表堆（Table Heap）。

在 PageFile + SlottedPage 之上管理单张表的行记录：
- 页号连续为 0 .. page_count - 1，每行由 RID(page_id, slot_id) 唯一定位。
- 插入优先写最后一页，放不下时直接追加新页。
- 扫描表时按页号顺序遍历所有页。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from touchdb.catalog import Row, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.page_file import PageFile
from touchdb.storage.row_codec import decode_row, encode_row
from touchdb.storage.slotted_page import MAX_RECORD_SIZE


@dataclass(frozen=True, order=True)
class RID:
    """记录物理位置（Record ID）：页号 + 页内槽位号。"""

    page_id: int
    slot_id: int


class TableHeap:
    """单张表的分页堆管理器，提供按 RID 增删改查与流式全表扫描。"""

    def __init__(self, schema: TableSchema, page_file: PageFile) -> None:
        self.schema = schema
        self.page_file = page_file
        self._closed = False

    @classmethod
    def create(
        cls,
        schema: TableSchema,
        file_path: Path | str,
        pool_size: int = 64,
    ) -> TableHeap:
        """新建 `.tdb` 表堆文件并初始化首页。"""
        page_file = PageFile(file_path, cache_size=pool_size)
        page_file.new_page()
        return cls(schema, page_file)

    @classmethod
    def open(
        cls,
        schema: TableSchema,
        file_path: Path | str,
        pool_size: int = 64,
    ) -> TableHeap:
        """打开已有 `.tdb` 表堆文件。"""
        path = Path(file_path)
        if not path.exists():
            raise DatabaseError(f"表堆文件不存在: '{path}'")
        page_file = PageFile(path, cache_size=pool_size)
        if page_file.page_count == 0:
            page_file.close()
            raise DatabaseError(f"表堆文件 '{path}' 已损坏：文件为空")
        return cls(schema, page_file)

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError(f"表 '{self.schema.name}' 的表堆已关闭")

    def _insert_encoded(self, record: bytes) -> RID:
        if len(record) > MAX_RECORD_SIZE:
            raise DatabaseError(f"记录长度 {len(record)} 字节超出单页上限 {MAX_RECORD_SIZE} 字节")

        last_id = self.page_file.page_count - 1
        page = self.page_file.get_page(last_id)
        slot_id = page.insert_record(record)
        if slot_id is not None:
            self.page_file.mark_dirty(last_id)
            return RID(last_id, slot_id)

        new_page = self.page_file.new_page()
        slot_id = new_page.insert_record(record)
        assert slot_id is not None
        self.page_file.mark_dirty(new_page.page_id)
        return RID(new_page.page_id, slot_id)

    def insert_row(self, row: Row) -> RID:
        """编码并插入一行：优先写入尾页，尾页满了就追加新页。"""
        self._ensure_open()
        return self._insert_encoded(encode_row(self.schema, row))

    def get_row(self, rid: RID) -> Row | None:
        """按 RID 读取并解码一行；已删除槽位返回 None。"""
        self._ensure_open()
        raw = self.page_file.get_page(rid.page_id).get_record(rid.slot_id)
        return None if raw is None else decode_row(self.schema, raw)

    def delete_row(self, rid: RID) -> bool:
        """按 RID 逻辑删除一行；已删除返回 False。"""
        self._ensure_open()
        deleted = self.page_file.get_page(rid.page_id).delete_record(rid.slot_id)
        if deleted:
            self.page_file.mark_dirty(rid.page_id)
        return deleted

    def update_row(self, rid: RID, new_row: Row) -> RID:
        """更新指定 RID 的行：能原地覆写就留在原位，否则删旧插新并返回新 RID。"""
        self._ensure_open()
        new_record = encode_row(self.schema, new_row)
        if len(new_record) > MAX_RECORD_SIZE:
            raise DatabaseError(f"记录长度 {len(new_record)} 字节超出单页上限 {MAX_RECORD_SIZE} 字节")

        page = self.page_file.get_page(rid.page_id)
        if page.update_record(rid.slot_id, new_record):
            self.page_file.mark_dirty(rid.page_id)
            return rid

        page.delete_record(rid.slot_id)
        self.page_file.mark_dirty(rid.page_id)
        return self._insert_encoded(new_record)

    def iter_rows_with_rid(self) -> Iterator[tuple[RID, Row]]:
        """流式遍历全表存活记录，产出 (RID, Row)。"""
        self._ensure_open()
        for page_id in range(self.page_file.page_count):
            page = self.page_file.get_page(page_id)
            entries = [
                (RID(page_id, slot_id), decode_row(self.schema, raw))
                for slot_id, raw in page.iter_records()
            ]
            yield from entries

    def iter_rows(self) -> Iterator[Row]:
        """流式遍历全表存活行。"""
        for _, row in self.iter_rows_with_rid():
            yield row

    def flush(self) -> None:
        """把脏页全部刷回磁盘。"""
        self._ensure_open()
        self.page_file.flush()

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.page_file.close()
        finally:
            self._closed = True

    def drop(self) -> None:
        """关闭句柄并删除对应的 `.tdb` 文件。"""
        try:
            self.page_file.delete_file()
        finally:
            self._closed = True

    def __enter__(self) -> TableHeap:
        self._ensure_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
