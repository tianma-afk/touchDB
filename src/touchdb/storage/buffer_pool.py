"""LRU 缓冲池管理器（Buffer Pool Manager）。

职责：
- 在内存里缓存最多 pool_size 个 4KB 槽页（`_frames`）。
- 正在被使用的页带有 `pin_count > 0`，禁止淘汰；`pin_count` 降为 0 时进入 `_evictable`（OrderedDict）尾部。
- 缓冲池满时从 `_evictable` 队头淘汰最久未使用的非 pin 页；若为脏页先写回磁盘。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

from touchdb.errors import DatabaseError
from touchdb.storage.disk_manager import DiskManager
from touchdb.storage.slotted_page import INVALID_PAGE_ID, SlottedPage


@dataclass
class BufferFrame:
    """缓冲池中的单个页帧：槽页对象、固定引用计数与脏页标志。"""

    page_id: int
    page: SlottedPage
    pin_count: int = 1
    is_dirty: bool = False


class BufferPoolManager:
    """定容 LRU 缓冲池，衔接 DiskManager 与上层 TableHeap。"""

    def __init__(self, disk_manager: DiskManager, pool_size: int = 64) -> None:
        if isinstance(pool_size, bool) or not isinstance(pool_size, int) or pool_size < 1:
            raise DatabaseError(f"pool_size must be an integer >= 1, got {pool_size!r}")

        self.disk_manager = disk_manager
        self.pool_size = pool_size
        self._frames: dict[int, BufferFrame] = {}
        self._evictable: OrderedDict[int, None] = OrderedDict()
        self._closed = False

        self.hit_count = 0
        self.miss_count = 0
        self.evict_count = 0
        self.flush_count = 0

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError("BufferPoolManager is already closed")

    def _evict_if_full(self) -> None:
        """若缓冲池已满，淘汰队头最久未使用的非 pin 页（脏页先刷盘）。"""
        if len(self._frames) < self.pool_size:
            return
        if not self._evictable:
            raise DatabaseError(
                f"Buffer pool is full ({self.pool_size} pages) and all pages are pinned"
            )
        evicted_id = next(iter(self._evictable))
        frame = self._frames[evicted_id]
        if frame.is_dirty:
            self.disk_manager.write_page(evicted_id, frame.page.to_bytes())
            frame.is_dirty = False
            self.flush_count += 1
        self._evictable.pop(evicted_id)
        del self._frames[evicted_id]
        self.evict_count += 1

    def fetch_page(self, page_id: int) -> SlottedPage:
        """获取指定页并增加 pin_count：命中直接返回，未命中从磁盘加载。"""
        self._ensure_open()
        if page_id in self._frames:
            self.hit_count += 1
            frame = self._frames[page_id]
            self._evictable.pop(page_id, None)
            frame.pin_count += 1
            return frame.page

        if len(self._frames) >= self.pool_size and not self._evictable:
            raise DatabaseError(
                f"Buffer pool is full ({self.pool_size} pages) and all pages are pinned"
            )
        page = SlottedPage.from_bytes(self.disk_manager.read_page(page_id))
        if page.page_id != page_id:
            raise DatabaseError(f"Page header mismatch: expected {page_id}, got {page.page_id}")

        self._evict_if_full()
        self.miss_count += 1
        self._frames[page_id] = BufferFrame(page_id=page_id, page=page, pin_count=1, is_dirty=False)
        return page

    def new_page(self, next_page_id: int = INVALID_PAGE_ID) -> SlottedPage:
        """向磁盘申请新页，初始化为空白 SlottedPage 并放入缓冲池（pin_count=1, is_dirty=True）。"""
        self._ensure_open()
        self._evict_if_full()
        page_id = self.disk_manager.allocate_page()
        page = SlottedPage.create(page_id, next_page_id=next_page_id)
        # 磁盘上此时还是全零页，内存中已有页头，因此标脏等待刷盘
        self._frames[page_id] = BufferFrame(page_id=page_id, page=page, pin_count=1, is_dirty=True)
        return page

    def unpin_page(self, page_id: int, is_dirty: bool = False) -> None:
        """减少一次 pin 引用；降为 0 时加入 LRU 淘汰队列尾部。"""
        self._ensure_open()
        frame = self._frames.get(page_id)
        if frame is None:
            raise DatabaseError(f"Page {page_id} is not in the buffer pool")
        if frame.pin_count <= 0:
            raise DatabaseError(f"Cannot unpin page {page_id}: pin_count is already 0")

        frame.pin_count -= 1
        if is_dirty:
            frame.is_dirty = True
        if frame.pin_count == 0:
            self._evictable[page_id] = None
            self._evictable.move_to_end(page_id, last=True)

    def flush_page(self, page_id: int) -> bool:
        """若指定页在缓冲池中且为脏页，将其写回磁盘。"""
        self._ensure_open()
        frame = self._frames.get(page_id)
        if frame is None or not frame.is_dirty:
            return False
        self.disk_manager.write_page(page_id, frame.page.to_bytes())
        frame.is_dirty = False
        self.flush_count += 1
        return True

    def flush_all_pages(self) -> int:
        """将缓冲池中所有脏页按页号顺序写回磁盘，返回刷盘页数。"""
        self._ensure_open()
        return sum(1 for pid in sorted(self._frames) if self.flush_page(pid))

    def dirty_page_ids(self) -> list[int]:
        """按页号升序返回所有脏页 ID。"""
        self._ensure_open()
        return sorted(pid for pid, frame in self._frames.items() if frame.is_dirty)

    def discard_all_pages(self) -> None:
        """丢弃全部缓存页且不写回（供事务回滚使用）。"""
        self._ensure_open()
        self._frames.clear()
        self._evictable.clear()

    def delete_page(self, page_id: int) -> None:
        """从缓冲池和磁盘删除指定页；若仍被 pin 则拒绝。"""
        self._ensure_open()
        frame = self._frames.get(page_id)
        if frame is not None:
            if frame.pin_count > 0:
                raise DatabaseError(f"Cannot delete pinned page {page_id}")
            self._evictable.pop(page_id, None)
            del self._frames[page_id]
        self.disk_manager.deallocate_page(page_id)

    def hit_rate(self) -> float:
        total = self.hit_count + self.miss_count
        return self.hit_count / total if total else 0.0

    def stats(self) -> dict[str, int | float]:
        return {
            "pool_size": self.pool_size,
            "cached_pages": len(self._frames),
            "pinned_pages": sum(1 for f in self._frames.values() if f.pin_count > 0),
            "dirty_pages": sum(1 for f in self._frames.values() if f.is_dirty),
            "hit_count": self.hit_count,
            "miss_count": self.miss_count,
            "hit_rate": self.hit_rate(),
            "evict_count": self.evict_count,
            "flush_count": self.flush_count,
        }

    def close(self) -> None:
        """刷盘所有脏页并清空缓存（不关闭底层 DiskManager）。"""
        if self._closed:
            return
        try:
            if not self.disk_manager._closed:
                self.flush_all_pages()
        finally:
            self._frames.clear()
            self._evictable.clear()
            self._closed = True

    def __enter__(self) -> BufferPoolManager:
        self._ensure_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
