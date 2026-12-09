"""分页表堆（Table Heap）。

在 BufferPoolManager + SlottedPage 之上，将一张表的 `.tdb` 文件组织为单向页链表：
- 每行由 RID(page_id, slot_id) 唯一定位。
- 插入优先写尾页 `tail_page_id`，放不下时分配新页并挂到链表末尾。
- 扫描表时逐页 fetch -> 读取 -> unpin，保证低缓冲池容量下也能安全扫描整张表。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from touchdb.catalog import Row, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.buffer_pool import BufferPoolManager
from touchdb.storage.disk_manager import DiskManager
from touchdb.storage.journal import UndoJournal
from touchdb.storage.row_codec import decode_row, encode_row
from touchdb.storage.slotted_page import INVALID_PAGE_ID, MAX_RECORD_SIZE, SlottedPage


@dataclass(frozen=True, order=True)
class RID:
    """记录物理位置（Record ID）：页号 + 页内槽位号。"""

    page_id: int
    slot_id: int


class TableHeap:
    """单张表的分页堆管理器，提供按 RID 增删改查与流式全表扫描。"""

    def __init__(
        self,
        schema: TableSchema,
        disk_manager: DiskManager,
        buffer_pool: BufferPoolManager,
        first_page_id: int = 0,
        tail_page_id: int | None = None,
    ) -> None:
        self.schema = schema
        self.disk_manager = disk_manager
        self.buffer_pool = buffer_pool
        self.first_page_id = first_page_id
        self._closed = False
        self.tail_page_id = (
            self._find_tail_page_id() if tail_page_id is None else tail_page_id
        )

    @classmethod
    def create(
        cls,
        schema: TableSchema,
        file_path: Path | str,
        pool_size: int = 64,
        journal: UndoJournal | None = None,
    ) -> TableHeap:
        """新建 `.tdb` 表堆文件并初始化首页。"""
        disk_manager = DiskManager(file_path)
        if journal is not None:
            disk_manager.attach_journal(journal)
        buffer_pool = BufferPoolManager(disk_manager, pool_size=pool_size)
        first_page = buffer_pool.new_page()
        first_id = first_page.page_id
        buffer_pool.unpin_page(first_id, is_dirty=True)
        buffer_pool.flush_page(first_id)
        return cls(schema, disk_manager, buffer_pool, first_id, first_id)

    @classmethod
    def open(
        cls,
        schema: TableSchema,
        file_path: Path | str,
        first_page_id: int = 0,
        pool_size: int = 64,
        journal: UndoJournal | None = None,
    ) -> TableHeap:
        """打开已有 `.tdb` 表堆文件并定位链表尾页。"""
        path = Path(file_path)
        if not path.exists():
            raise DatabaseError(f"Table heap file does not exist: '{path}'")
        disk_manager = DiskManager(path)
        if journal is not None:
            disk_manager.attach_journal(journal)
        buffer_pool = BufferPoolManager(disk_manager, pool_size=pool_size)
        try:
            return cls(schema, disk_manager, buffer_pool, first_page_id)
        except Exception:
            buffer_pool.close()
            disk_manager.close()
            raise

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError(f"TableHeap for '{self.schema.name}' is already closed")

    def _iter_pages[T](self, extract: Callable[[SlottedPage], T]) -> Iterator[T]:
        """沿页链表逐页读取并在 yield 前 unpin，最多只同时 pin 1 页。"""
        self._ensure_open()
        page_id = self.first_page_id
        visited: set[int] = set()
        while page_id != INVALID_PAGE_ID:
            if page_id in visited:
                raise DatabaseError(f"Cycle detected in table heap at page {page_id}")
            visited.add(page_id)

            page = self.buffer_pool.fetch_page(page_id)
            try:
                next_id = page.next_page_id
                result = extract(page)
            finally:
                self.buffer_pool.unpin_page(page_id, is_dirty=False)
            yield result
            page_id = next_id

    def _find_tail_page_id(self) -> int:
        tail_id = self.first_page_id
        for page_id in self._iter_pages(lambda page: page.page_id):
            tail_id = page_id
        return tail_id

    def insert_row(self, row: Row) -> RID:
        """编码并插入一行：优先写入尾页，尾页满了就分配新页接到链表尾。"""
        self._ensure_open()
        record = encode_row(self.schema, row)
        if len(record) > MAX_RECORD_SIZE:
            raise DatabaseError(f"Record size {len(record)} exceeds max {MAX_RECORD_SIZE}")

        tail_id = self.tail_page_id
        tail_page = self.buffer_pool.fetch_page(tail_id)
        slot_id = tail_page.insert_record(record)
        if slot_id is not None:
            self.buffer_pool.unpin_page(tail_id, is_dirty=True)
            return RID(tail_id, slot_id)

        # 尾页空间不足，分配新页并串联
        try:
            new_page = self.buffer_pool.new_page()
        except Exception:
            self.buffer_pool.unpin_page(tail_id, is_dirty=False)
            raise

        new_id = new_page.page_id
        try:
            new_slot_id = new_page.insert_record(record)
            assert new_slot_id is not None
            tail_page.next_page_id = new_id
            self.tail_page_id = new_id
            return RID(new_id, new_slot_id)
        finally:
            self.buffer_pool.unpin_page(new_id, is_dirty=True)
            self.buffer_pool.unpin_page(tail_id, is_dirty=(self.tail_page_id == new_id))

    def get_row(self, rid: RID) -> Row | None:
        """按 RID 读取并解码一行；已删除槽位返回 None。"""
        self._ensure_open()
        page = self.buffer_pool.fetch_page(rid.page_id)
        try:
            raw = page.get_record(rid.slot_id)
        finally:
            self.buffer_pool.unpin_page(rid.page_id, is_dirty=False)
        return None if raw is None else decode_row(self.schema, raw)

    def delete_row(self, rid: RID) -> bool:
        """按 RID 逻辑删除一行；已删除返回 False。"""
        self._ensure_open()
        page = self.buffer_pool.fetch_page(rid.page_id)
        deleted = False
        try:
            deleted = page.delete_record(rid.slot_id)
            return deleted
        finally:
            self.buffer_pool.unpin_page(rid.page_id, is_dirty=deleted)

    def update_row(self, rid: RID, new_row: Row) -> RID:
        """更新指定 RID 的行：能留在原页就原地更新，原页放不下则删旧插新并返回新 RID。"""
        self._ensure_open()
        new_record = encode_row(self.schema, new_row)
        if len(new_record) > MAX_RECORD_SIZE:
            raise DatabaseError(f"Record size {len(new_record)} exceeds max {MAX_RECORD_SIZE}")

        page = self.buffer_pool.fetch_page(rid.page_id)
        is_dirty = False
        try:
            if page.update_record(rid.slot_id, new_record):
                is_dirty = True
                return rid
            # 原页放不下：删除旧记录，随后释放原页再插入到尾页
            page.delete_record(rid.slot_id)
            is_dirty = True
        finally:
            self.buffer_pool.unpin_page(rid.page_id, is_dirty=is_dirty)

        return self.insert_row(new_row)

    def iter_rows_with_rid(self) -> Iterator[tuple[RID, Row]]:
        """流式遍历全表存活记录，产出 (RID, Row)。"""
        for entries in self._iter_pages(
            lambda page: [
                (RID(page.page_id, slot_id), decode_row(self.schema, raw))
                for slot_id, raw in page.iter_records()
            ]
        ):
            yield from entries

    def iter_rows(self) -> Iterator[Row]:
        """流式遍历全表存活行。"""
        for _, row in self.iter_rows_with_rid():
            yield row

    def page_stats_list(self) -> list[dict[str, int | float]]:
        return list(self._iter_pages(lambda page: page.page_stats()))

    def stats(self) -> dict[str, object]:
        self._ensure_open()
        return {
            "first_page_id": self.first_page_id,
            "tail_page_id": self.tail_page_id,
            "buffer_pool": self.buffer_pool.stats(),
            "disk": self.disk_manager.stats(),
        }

    def journal_dirty_pages(self) -> None:
        """事务进行中，先把缓冲池内全部脏页的旧镜像记入回滚日志。"""
        self._ensure_open()
        for page_id in self.buffer_pool.dirty_page_ids():
            self.disk_manager.journal_page(page_id)

    def flush(self) -> None:
        """把脏页全部刷回磁盘（事务中会先备份旧镜像）。"""
        self._ensure_open()
        self.journal_dirty_pages()
        self.buffer_pool.flush_all_pages()

    def reload(self) -> None:
        """回滚还原文件后清空缓冲池、重开磁盘文件并重新定位尾页。"""
        self._ensure_open()
        self.buffer_pool.discard_all_pages()
        self.disk_manager.reload()
        self.tail_page_id = self._find_tail_page_id()

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.buffer_pool.close()
        finally:
            self.disk_manager.close()
            self._closed = True

    def drop(self) -> None:
        """关闭缓冲池并删除对应的 `.tdb` 文件。"""
        try:
            if not self._closed:
                self.buffer_pool.close()
        finally:
            self.disk_manager.delete_file()
            self._closed = True

    def __enter__(self) -> TableHeap:
        self._ensure_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
