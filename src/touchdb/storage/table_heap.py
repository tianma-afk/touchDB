"""分页表堆（Table Heap）管理。

在 `BufferPoolManager` 与 `SlottedPage` 之上，将单张表的 `.tdb` 文件组织为单向页链表：
- 每条记录由 `RID(page_id, slot_id)` 唯一标识。
- 插入优先写入尾页 `_tail_page_id`；尾页放不下时分配新页并更新链表指针。
- 遍历表时逐页加载并在 `finally` 中立即 `unpin`，避免在低容量缓冲池下耗尽固定槽位。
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
    """记录物理定位符（Record ID），由页号与页内槽位号组成。"""

    page_id: int
    slot_id: int


class TableHeap:
    """管理单张表的分页堆文件，提供按 RID 增删改查与流式全表扫描。"""

    def __init__(
        self,
        schema: TableSchema,
        disk_manager: DiskManager,
        buffer_pool: BufferPoolManager,
        first_page_id: int = 0,
        tail_page_id: int | None = None,
    ) -> None:
        if (
            isinstance(first_page_id, bool)
            or not isinstance(first_page_id, int)
            or first_page_id < 0
            or first_page_id == INVALID_PAGE_ID
        ):
            raise DatabaseError(f"Invalid first_page_id: {first_page_id!r}")

        self.schema = schema
        self.disk_manager = disk_manager
        self.buffer_pool = buffer_pool
        self.first_page_id = first_page_id
        self._closed = False
        self._tail_page_id = (
            self._find_tail_page_id() if tail_page_id is None else tail_page_id
        )

    @property
    def tail_page_id(self) -> int:
        """返回当前缓存的链表尾页页号。"""
        return self._tail_page_id

    @classmethod
    def create(
        cls,
        schema: TableSchema,
        file_path: Path | str,
        pool_size: int = 64,
        journal: UndoJournal | None = None,
    ) -> TableHeap:
        """创建新的 `.tdb` 表堆文件，分配并刷盘首页后返回 `TableHeap`；可选挂上回滚日志。"""
        disk_manager = DiskManager(file_path)
        if journal is not None:
            disk_manager.attach_journal(journal)
        buffer_pool: BufferPoolManager | None = None
        try:
            buffer_pool = BufferPoolManager(disk_manager, pool_size=pool_size)
            first_page = buffer_pool.new_page()
            first_page_id = first_page.page_id
            buffer_pool.unpin_page(first_page_id, is_dirty=True)
            buffer_pool.flush_page(first_page_id)
        except Exception:
            if buffer_pool is not None:
                buffer_pool.close()
            disk_manager.close()
            raise

        return cls(
            schema=schema,
            disk_manager=disk_manager,
            buffer_pool=buffer_pool,
            first_page_id=first_page_id,
            tail_page_id=first_page_id,
        )

    @classmethod
    def open(
        cls,
        schema: TableSchema,
        file_path: Path | str,
        first_page_id: int = 0,
        pool_size: int = 64,
        journal: UndoJournal | None = None,
    ) -> TableHeap:
        """打开已有 `.tdb` 表堆文件并定位链表尾页；可选挂上回滚日志。"""
        path = Path(file_path)
        if not path.exists():
            raise DatabaseError(f"Table heap file does not exist: '{path}'")

        disk_manager = DiskManager(path)
        if journal is not None:
            disk_manager.attach_journal(journal)
        buffer_pool: BufferPoolManager | None = None
        try:
            buffer_pool = BufferPoolManager(disk_manager, pool_size=pool_size)
            return cls(
                schema=schema,
                disk_manager=disk_manager,
                buffer_pool=buffer_pool,
                first_page_id=first_page_id,
            )
        except Exception:
            if buffer_pool is not None:
                buffer_pool.close()
            disk_manager.close()
            raise

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError(
                f"TableHeap for table '{self.schema.name}' is already closed"
            )

    def _iter_page_chain[Item](
        self, extract: Callable[[SlottedPage], Item]
    ) -> Iterator[Item]:
        """按链表顺序逐页提取数据，并在 `yield` 前完成 `unpin` 以控制 pin 占用为 1。"""
        self._ensure_open()
        current_page_id = self.first_page_id
        visited: set[int] = set()

        while current_page_id != INVALID_PAGE_ID:
            if current_page_id in visited:
                raise DatabaseError(
                    f"Cycle detected in table heap page chain at page {current_page_id}"
                )
            visited.add(current_page_id)

            page = self.buffer_pool.fetch_page(current_page_id)
            try:
                next_page_id = page.next_page_id
                extracted = extract(page)
            finally:
                self.buffer_pool.unpin_page(current_page_id, is_dirty=False)

            yield extracted
            current_page_id = next_page_id

    def _find_tail_page_id(self) -> int:
        """沿页链表遍历至末尾并返回尾页页号。"""
        tail_page_id = self.first_page_id
        for page_id in self._iter_page_chain(lambda page: page.page_id):
            tail_page_id = page_id
        return tail_page_id

    def insert_row(self, row: Row) -> RID:
        """编码并插入一行记录；尾页空间不足时自动分配新页串联并返回新 RID。"""
        self._ensure_open()
        record = encode_row(self.schema, row)
        if len(record) > MAX_RECORD_SIZE:
            raise DatabaseError(
                f"Record size {len(record)} exceeds max page record size {MAX_RECORD_SIZE}"
            )

        old_tail_id = self._tail_page_id
        old_tail_page = self.buffer_pool.fetch_page(old_tail_id)
        old_tail_pinned = True
        old_tail_dirty = False
        try:
            slot_id = old_tail_page.insert_record(record)
            if slot_id is not None:
                old_tail_dirty = True
                return RID(old_tail_id, slot_id)

            new_page = self.buffer_pool.new_page()
            new_page_id = new_page.page_id
            new_page_dirty = False
            try:
                new_slot_id = new_page.insert_record(record)
                if new_slot_id is None:
                    raise DatabaseError(
                        "Failed to insert record into newly allocated page"
                    )
                new_page_dirty = True
                old_tail_page.next_page_id = new_page_id
                # 先将原尾页标脏释放，避免新页更新期间不必要地占住两个 pin
                self.buffer_pool.unpin_page(old_tail_id, is_dirty=True)
                old_tail_pinned = False
                self._tail_page_id = new_page_id
                return RID(new_page_id, new_slot_id)
            finally:
                self.buffer_pool.unpin_page(new_page_id, is_dirty=new_page_dirty)
        finally:
            if old_tail_pinned:
                self.buffer_pool.unpin_page(old_tail_id, is_dirty=old_tail_dirty)

    def get_row(self, rid: RID) -> Row | None:
        """按 RID 读取并解码单行记录；已删除槽位返回 None。"""
        self._ensure_open()
        if not isinstance(rid, RID):
            raise DatabaseError(f"Expected RID, got {type(rid).__name__}")

        page = self.buffer_pool.fetch_page(rid.page_id)
        try:
            raw_record = page.get_record(rid.slot_id)
        finally:
            self.buffer_pool.unpin_page(rid.page_id, is_dirty=False)

        if raw_record is None:
            return None
        return decode_row(self.schema, raw_record)

    def delete_row(self, rid: RID) -> bool:
        """按 RID 逻辑删除记录；成功删除返回 True，已删除返回 False。"""
        self._ensure_open()
        if not isinstance(rid, RID):
            raise DatabaseError(f"Expected RID, got {type(rid).__name__}")

        page = self.buffer_pool.fetch_page(rid.page_id)
        deleted = False
        try:
            deleted = page.delete_record(rid.slot_id)
            return deleted
        finally:
            self.buffer_pool.unpin_page(rid.page_id, is_dirty=deleted)

    def update_row(self, rid: RID, new_row: Row) -> RID:
        """更新指定 RID 的记录；页内空间不足时删旧插新并返回迁移后的新 RID。"""
        self._ensure_open()
        if not isinstance(rid, RID):
            raise DatabaseError(f"Expected RID, got {type(rid).__name__}")

        new_record = encode_row(self.schema, new_row)
        if len(new_record) > MAX_RECORD_SIZE:
            raise DatabaseError(
                f"Record size {len(new_record)} exceeds max page record size {MAX_RECORD_SIZE}"
            )

        page = self.buffer_pool.fetch_page(rid.page_id)
        is_dirty = False
        needs_relocate = False
        try:
            if page.update_record(rid.slot_id, new_record):
                is_dirty = True
                return rid
            if not page.delete_record(rid.slot_id):
                raise DatabaseError(
                    f"Slot {rid.slot_id} is deleted and cannot be updated"
                )
            is_dirty = True
            needs_relocate = True
        finally:
            self.buffer_pool.unpin_page(rid.page_id, is_dirty=is_dirty)

        if needs_relocate:
            return self.insert_row(new_row)
        return rid

    def iter_rows_with_rid(self) -> Iterator[tuple[RID, Row]]:
        """按页链表与槽位顺序遍历全表存活记录，产出 `(RID, Row)`。"""
        for page_entries in self._iter_page_chain(
            lambda page: [
                (RID(page.page_id, slot_id), decode_row(self.schema, raw_record))
                for slot_id, raw_record in page.iter_records()
            ]
        ):
            yield from page_entries

    def iter_rows(self) -> Iterator[Row]:
        """按页链表顺序流式遍历全表所有存活行。"""
        for _, row in self.iter_rows_with_rid():
            yield row

    def page_stats_list(self) -> list[dict[str, int | float]]:
        """收集链表中每一页的底层空间与链表统计信息。"""
        return list(self._iter_page_chain(lambda page: page.page_stats()))

    def stats(self) -> dict[str, object]:
        """汇总当前表堆的缓冲池与磁盘统计信息。"""
        self._ensure_open()
        return {
            "first_page_id": self.first_page_id,
            "tail_page_id": self._tail_page_id,
            "buffer_pool": self.buffer_pool.stats(),
            "disk": self.disk_manager.stats(),
        }

    def flush(self) -> None:
        """将缓冲池中的所有脏页刷写至磁盘；事务进行中先批量备份旧镜像，日志只需落盘一次。"""
        self._ensure_open()
        self.journal_dirty_pages()
        self.buffer_pool.flush_all_pages()

    def journal_dirty_pages(self) -> None:
        """事务进行中，把缓冲池里所有脏页的旧镜像先备份进日志（只备份不写页）；没有事务时什么都不做。"""
        self._ensure_open()
        for page_id in self.buffer_pool.dirty_page_ids():
            self.disk_manager.journal_page(page_id)

    def reload(self) -> None:
        """回滚还原数据文件之后调用：丢弃缓冲池缓存，重新读取磁盘状态并重新定位尾页。"""
        self._ensure_open()
        self.buffer_pool.discard_all_pages()
        self.disk_manager.reload()
        self._tail_page_id = self._find_tail_page_id()

    def close(self) -> None:
        """幂等刷盘并关闭缓冲池与底层 `.tdb` 文件句柄。"""
        if self._closed:
            return
        try:
            self.buffer_pool.close()
        finally:
            self.disk_manager.close()
            self._closed = True

    def drop(self) -> None:
        """关闭缓冲池并删除对应的 `.tdb` 表文件。"""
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
