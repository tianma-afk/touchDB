"""页式缓冲池管理器（Buffer Pool Manager）。

在 DiskManager 与上层表存储之间提供定容的内存页缓存与 O(1) LRU 淘汰：
- 使用 `_frames` 按页号索引所有已缓存的 BufferFrame（含 SlottedPage、pin_count、is_dirty）。
- 使用 `_evictable`（OrderedDict）维护所有 `pin_count == 0` 的可淘汰页队列，
  刚降为 0 的页入队尾，淘汰时从队头弹出最久未使用的非 pin 页。
- 若缓冲池已满且所有页均处于 pin 状态（`_evictable` 为空），拒绝继续加载或分配并抛出 DatabaseError。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

from touchdb.errors import DatabaseError
from touchdb.storage.disk_manager import DiskManager
from touchdb.storage.slotted_page import INVALID_PAGE_ID, SlottedPage


def _validate_page_id_type(page_id: int) -> None:
    if isinstance(page_id, bool) or not isinstance(page_id, int):
        raise DatabaseError(f"page_id must be an integer, got {page_id!r}")


@dataclass
class BufferFrame:
    """缓冲池中的单个页帧，记录槽页对象、固定计数与脏页状态。"""

    page_id: int
    page: SlottedPage
    pin_count: int = 1
    is_dirty: bool = False


class BufferPoolManager:
    """定容缓冲池管理器：负责页缓存、Pin/Unpin 保护、LRU 淘汰与脏页刷盘。"""

    def __init__(self, disk_manager: DiskManager, pool_size: int = 64) -> None:
        if disk_manager is None:
            raise DatabaseError("disk_manager cannot be None")
        if isinstance(pool_size, bool) or not isinstance(pool_size, int) or pool_size < 1:
            raise DatabaseError(
                f"pool_size must be an integer >= 1, got {pool_size!r}"
            )

        self._disk_manager = disk_manager
        self._pool_size = pool_size
        self._frames: dict[int, BufferFrame] = {}
        self._evictable: OrderedDict[int, None] = OrderedDict()
        self._closed = False

        self.hit_count: int = 0
        self.miss_count: int = 0
        self.evict_count: int = 0
        self.flush_count: int = 0

    @property
    def pool_size(self) -> int:
        return self._pool_size

    @property
    def disk_manager(self) -> DiskManager:
        return self._disk_manager

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError("BufferPoolManager is already closed")

    def _evict_one(self) -> int:
        """从可淘汰队列队头驱逐最久未使用的非 pin 页；脏页先刷盘再移除。"""
        if not self._evictable:
            raise DatabaseError(
                f"Buffer pool is full ({self._pool_size} pages) and all pages are pinned"
            )

        evicted_id, _ = self._evictable.popitem(last=False)
        frame = self._frames[evicted_id]
        if frame.is_dirty:
            try:
                self._disk_manager.write_page(evicted_id, frame.page.to_bytes())
            except Exception:
                self._evictable[evicted_id] = None
                self._evictable.move_to_end(evicted_id, last=False)
                raise
            frame.is_dirty = False
            self.flush_count += 1

        del self._frames[evicted_id]
        self.evict_count += 1
        return evicted_id

    def fetch_page(self, page_id: int) -> SlottedPage:
        """获取指定页：命中缓存直接返回并加 pin；未命中则按 LRU 淘汰后从磁盘加载。"""
        self._ensure_open()
        _validate_page_id_type(page_id)

        if page_id in self._frames:
            self.hit_count += 1
            frame = self._frames[page_id]
            if frame.pin_count == 0:
                self._evictable.pop(page_id, None)
            frame.pin_count += 1
            return frame.page

        # 缓冲池已满且全部被 pin 时先快速报错，避免无意义的磁盘读取
        if len(self._frames) >= self._pool_size and not self._evictable:
            raise DatabaseError(
                f"Buffer pool is full ({self._pool_size} pages) and all pages are pinned"
            )

        raw_bytes = self._disk_manager.read_page(page_id)
        page = SlottedPage.from_bytes(raw_bytes)
        if page.page_id != page_id:
            raise DatabaseError(
                f"Corrupted page header: expected page_id {page_id}, got {page.page_id}"
            )

        if len(self._frames) >= self._pool_size:
            self._evict_one()

        self.miss_count += 1
        self._frames[page_id] = BufferFrame(
            page_id=page_id,
            page=page,
            pin_count=1,
            is_dirty=False,
        )
        return page

    def new_page(self, next_page_id: int = INVALID_PAGE_ID) -> SlottedPage:
        """分配新页并初始化为空白 SlottedPage 放入缓冲池（pin_count=1, is_dirty=True）。"""
        self._ensure_open()
        if (
            isinstance(next_page_id, bool)
            or not isinstance(next_page_id, int)
            or not (0 <= next_page_id <= INVALID_PAGE_ID)
        ):
            raise DatabaseError(
                f"next_page_id must be an unsigned 32-bit integer, got {next_page_id!r}"
            )

        if len(self._frames) >= self._pool_size:
            if not self._evictable:
                raise DatabaseError(
                    f"Buffer pool is full ({self._pool_size} pages) and all pages are pinned"
                )
            self._evict_one()

        page_id = self._disk_manager.allocate_page()
        page = SlottedPage.create(page_id, next_page_id=next_page_id)
        # 新建页在内存中写入了 16 字节页头，而磁盘上此时仍是全零页，因此必须标记为脏页
        self._frames[page_id] = BufferFrame(
            page_id=page_id,
            page=page,
            pin_count=1,
            is_dirty=True,
        )
        return page

    def unpin_page(self, page_id: int, is_dirty: bool = False) -> None:
        """释放一次页固定引用；若 pin_count 降为 0，则放入 LRU 淘汰队列尾部。"""
        self._ensure_open()
        _validate_page_id_type(page_id)
        if page_id not in self._frames:
            raise DatabaseError(f"Page {page_id} is not in the buffer pool")

        frame = self._frames[page_id]
        if frame.pin_count <= 0:
            raise DatabaseError(
                f"Cannot unpin page {page_id}: pin_count is already 0"
            )

        frame.pin_count -= 1
        if is_dirty:
            frame.is_dirty = True
        if frame.pin_count == 0:
            self._evictable[page_id] = None
            self._evictable.move_to_end(page_id, last=True)

    def flush_page(self, page_id: int) -> bool:
        """若指定页在缓冲池中且为脏页，将其写回磁盘并清除脏标志。"""
        self._ensure_open()
        if isinstance(page_id, bool) or not isinstance(page_id, int):
            return False

        frame = self._frames.get(page_id)
        if frame is None or not frame.is_dirty:
            return False

        self._disk_manager.write_page(page_id, frame.page.to_bytes())
        frame.is_dirty = False
        self.flush_count += 1
        return True

    def flush_all_pages(self) -> int:
        """将缓冲池中的所有脏页（含仍被 pin 的页）写回磁盘，返回实际刷盘页数。"""
        self._ensure_open()
        flushed = 0
        for page_id in sorted(self._frames):
            if self.flush_page(page_id):
                flushed += 1
        return flushed

    def dirty_page_ids(self) -> list[int]:
        """按页号升序返回缓冲池中所有脏页的页号，仍被 pin 的脏页也包含在内。"""
        self._ensure_open()
        return sorted(page_id for page_id, frame in self._frames.items() if frame.is_dirty)

    def discard_all_pages(self) -> None:
        """丢弃全部缓存页且不写回，供回滚使用；被 pin 的页也强制丢弃。"""
        self._ensure_open()
        self._frames.clear()
        self._evictable.clear()

    def delete_page(self, page_id: int) -> None:
        """删除并回收指定页；若该页仍在缓冲池中被 pin，则拒绝删除。"""
        self._ensure_open()
        _validate_page_id_type(page_id)

        frame = self._frames.get(page_id)
        if frame is not None:
            if frame.pin_count > 0:
                raise DatabaseError(
                    f"Cannot delete pinned page {page_id} (pin_count={frame.pin_count})"
                )
            self._evictable.pop(page_id, None)
            del self._frames[page_id]

        self._disk_manager.deallocate_page(page_id)

    def hit_rate(self) -> float:
        """返回缓存命中率；尚无任何 fetch_page 访问时返回 0.0。"""
        total = self.hit_count + self.miss_count
        if total == 0:
            return 0.0
        return self.hit_count / total

    def stats(self) -> dict[str, int | float]:
        """返回缓冲池容量、当前驻留/固定/脏页数及命中淘汰统计信息。"""
        pinned_pages = sum(1 for frame in self._frames.values() if frame.pin_count > 0)
        dirty_pages = sum(1 for frame in self._frames.values() if frame.is_dirty)
        return {
            "pool_size": self._pool_size,
            "cached_pages": len(self._frames),
            "pinned_pages": pinned_pages,
            "dirty_pages": dirty_pages,
            "hit_count": self.hit_count,
            "miss_count": self.miss_count,
            "hit_rate": self.hit_rate(),
            "evict_count": self.evict_count,
            "flush_count": self.flush_count,
        }

    def close(self) -> None:
        """将脏页全部落盘并清空缓冲池缓存（幂等操作，不关闭底层 DiskManager）。"""
        if self._closed:
            return
        try:
            if not getattr(self._disk_manager, "_closed", False):
                self.flush_all_pages()
        finally:
            self._frames.clear()
            self._evictable.clear()
            self._closed = True

    def __enter__(self) -> BufferPoolManager:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()
