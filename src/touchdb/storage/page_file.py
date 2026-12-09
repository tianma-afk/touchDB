"""带轻量 LRU 缓存的 4KB 页文件管理器（PageFile）。

将磁盘分页读写与内存页缓存合二为一：
- 单张表独占一个 `.tdb` 文件，页号连续为 0 .. page_count - 1。
- 内存使用 OrderedDict 缓存最多 cache_size 个 SlottedPage，淘汰时若脏则写回磁盘。
"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from typing import BinaryIO

from touchdb.errors import DatabaseError
from touchdb.storage.slotted_page import PAGE_SIZE, SlottedPage


class PageFile:
    """管理单个 `.tdb` 文件的定长 4KB 页读写与定容 LRU 缓存。"""

    def __init__(self, file_path: Path | str, cache_size: int = 64) -> None:
        if not isinstance(file_path, (str, Path)) or not str(file_path).strip():
            raise DatabaseError(f"无效的数据库文件路径: {file_path!r}")
        if isinstance(cache_size, bool) or not isinstance(cache_size, int) or cache_size < 1:
            raise DatabaseError(f"缓存容量 cache_size 必须是 >= 1 的整数，收到 {cache_size!r}")

        self.file_path = Path(file_path)
        self.cache_size = cache_size
        self._file: BinaryIO | None = None
        self._page_count = 0
        # page_id -> [SlottedPage, is_dirty]
        self._cache: OrderedDict[int, list[object]] = OrderedDict()
        self._closed = False

        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._open_file()

    def _open_file(self) -> None:
        if not self.file_path.exists():
            self._file = self.file_path.open("w+b")
            self._page_count = 0
            return

        if self.file_path.is_dir():
            raise DatabaseError(f"数据库文件路径不能是目录: {self.file_path}")
        file_size = self.file_path.stat().st_size
        if file_size % PAGE_SIZE != 0:
            raise DatabaseError(
                f"数据库文件 '{self.file_path}' 已损坏：大小 {file_size} 字节未按 {PAGE_SIZE} 字节对齐"
            )
        self._file = self.file_path.open("r+b")
        self._page_count = file_size // PAGE_SIZE

    def _require_open(self) -> BinaryIO:
        if self._closed or self._file is None:
            raise DatabaseError(f"页文件 '{self.file_path}' 已关闭")
        return self._file

    def _write_page(self, page: SlottedPage) -> None:
        handle = self._require_open()
        handle.seek(page.page_id * PAGE_SIZE)
        handle.write(page.to_bytes())

    def _evict_if_full(self) -> None:
        if len(self._cache) < self.cache_size:
            return
        _, entry = self._cache.popitem(last=False)
        page, is_dirty = entry
        if is_dirty:
            self._write_page(page)  # type: ignore[arg-type]
            self._require_open().flush()

    @property
    def page_count(self) -> int:
        return self._page_count

    def get_page(self, page_id: int) -> SlottedPage:
        """读取指定页：命中缓存直接返回并刷新热度，未命中从磁盘加载。"""
        handle = self._require_open()
        if isinstance(page_id, bool) or not isinstance(page_id, int) or not (0 <= page_id < self._page_count):
            raise DatabaseError(f"页号 {page_id!r} 超出范围 [0, {self._page_count})")

        if page_id in self._cache:
            self._cache.move_to_end(page_id)
            return self._cache[page_id][0]  # type: ignore[return-value]

        handle.seek(page_id * PAGE_SIZE)
        page = SlottedPage.from_bytes(handle.read(PAGE_SIZE))
        if page.page_id != page_id:
            raise DatabaseError(f"页头页号不匹配：期望 {page_id}，实际为 {page.page_id}")

        self._evict_if_full()
        self._cache[page_id] = [page, False]
        return page

    def new_page(self) -> SlottedPage:
        """在文件末尾追加空白 4KB 槽页并放入缓存。"""
        self._require_open()
        page_id = self._page_count
        page = SlottedPage.create(page_id)
        self._write_page(page)
        self._require_open().flush()
        self._page_count += 1

        self._evict_if_full()
        self._cache[page_id] = [page, False]
        return page

    def mark_dirty(self, page_id: int) -> None:
        """标记缓存中的指定页为脏页，等待 flush 或淘汰时写回。"""
        self._require_open()
        entry = self._cache.get(page_id)
        if entry is None:
            raise DatabaseError(f"页 {page_id} 不在缓存中")
        entry[1] = True
        self._cache.move_to_end(page_id)

    def flush(self) -> None:
        """将所有脏页按页号顺序写回磁盘并 flush。"""
        handle = self._require_open()
        wrote = False
        for page_id in sorted(self._cache):
            entry = self._cache[page_id]
            if entry[1]:
                self._write_page(entry[0])  # type: ignore[arg-type]
                entry[1] = False
                wrote = True
        if wrote:
            handle.flush()

    def close(self) -> None:
        """刷盘脏页、清空缓存并关闭文件句柄。"""
        if self._closed:
            return
        try:
            if self._file is not None and not self._file.closed:
                self.flush()
                self._file.close()
        finally:
            self._cache.clear()
            self._file = None
            self._closed = True

    def delete_file(self) -> None:
        """关闭句柄并删除 `.tdb` 文件（兼容 Windows 文件锁）。"""
        self.close()
        self.file_path.unlink(missing_ok=True)

    def __enter__(self) -> PageFile:
        self._require_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
