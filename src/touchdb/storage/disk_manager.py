"""页式磁盘管理器（Disk Manager）。

管理单张表对应的二进制 `.tdb` 文件，按 4KB（PAGE_SIZE）切分定长页：
- 页 i 位于文件偏移 i * 4096。
- 空闲页在磁盘上以全零表示；重新打开文件时扫描全零页头即可恢复空闲页集合。
- 挂接 UndoJournal 后，事务中覆盖任何已有页前会自动备份旧镜像并落盘。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO

from touchdb.errors import DatabaseError
from touchdb.storage.journal import UndoJournal
from touchdb.storage.slotted_page import HEADER_SIZE, PAGE_SIZE

_ZERO_HEADER = b"\x00" * HEADER_SIZE
_ZERO_PAGE = b"\x00" * PAGE_SIZE


class DiskManager:
    """负责单个 `.tdb` 文件的定长页读写、页分配与空闲页回收。"""

    def __init__(self, file_path: Path | str) -> None:
        if not isinstance(file_path, (str, Path)) or not str(file_path).strip():
            raise DatabaseError(f"Invalid database file path: {file_path!r}")

        self.file_path = Path(file_path)
        self._file: BinaryIO | None = None
        self._closed = False
        self._deleted = False
        self._page_count = 0
        self._free_pages: set[int] = set()
        self._journal: UndoJournal | None = None

        self.read_count = 0
        self.write_count = 0
        self.alloc_count = 0
        self.dealloc_count = 0

        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._open_file()

    def _open_file(self) -> None:
        if not self.file_path.exists():
            self._file = self.file_path.open("w+b")
            self._page_count = 0
            return

        if self.file_path.is_dir():
            raise DatabaseError(f"Database path is a directory: {self.file_path}")
        file_size = self.file_path.stat().st_size
        if file_size % PAGE_SIZE != 0:
            raise DatabaseError(
                f"Corrupted database file '{self.file_path}': size {file_size} not aligned to {PAGE_SIZE}"
            )

        self._file = self.file_path.open("r+b")
        self._page_count = file_size // PAGE_SIZE
        # 启动时扫描全零页头，恢复可复用的空闲页集合
        self._file.seek(0)
        for page_id in range(self._page_count):
            page_bytes = self._file.read(PAGE_SIZE)
            if page_bytes[:HEADER_SIZE] == _ZERO_HEADER:
                self._free_pages.add(page_id)

    def _require_open(self) -> BinaryIO:
        if self._closed or self._file is None:
            raise DatabaseError(f"DiskManager for '{self.file_path}' is already closed")
        return self._file

    def _check_page_id(self, page_id: int) -> None:
        if isinstance(page_id, bool) or not isinstance(page_id, int) or not (0 <= page_id < self._page_count):
            raise DatabaseError(f"Page ID {page_id!r} out of bounds [0, {self._page_count})")

    def _active_journal(self) -> UndoJournal | None:
        return self._journal if self._journal is not None and self._journal.is_active else None

    def _back_up_old_image(self, journal: UndoJournal, page_id: int) -> None:
        """记下原文件页数，并备份事务开始前已存在页的旧镜像（每页只记一次）。"""
        file_name = self.file_path.name
        journal.record_file_size(file_name, self._page_count)
        orig_count = journal.original_page_count(file_name)
        if orig_count is None or page_id >= orig_count or journal.has_page(file_name, page_id):
            return
        handle = self._require_open()
        handle.seek(page_id * PAGE_SIZE)
        journal.record_page(file_name, page_id, handle.read(PAGE_SIZE))

    def _write_raw(self, handle: BinaryIO, page_id: int, data: bytes | bytearray) -> None:
        # 写前日志规则：事务中覆盖数据页前，必须先确保旧镜像落盘
        journal = self._active_journal()
        if journal is not None:
            self._back_up_old_image(journal, page_id)
            journal.make_durable()
        handle.seek(page_id * PAGE_SIZE)
        handle.write(data)
        handle.flush()

    @property
    def page_count(self) -> int:
        return self._page_count

    @property
    def free_pages(self) -> set[int]:
        return set(self._free_pages)

    def attach_journal(self, journal: UndoJournal) -> None:
        self._journal = journal

    def journal_page(self, page_id: int) -> None:
        """只把旧镜像写入日志（不改数据页），供事务提交前批量备份。"""
        self._require_open()
        journal = self._active_journal()
        if journal is not None:
            self._check_page_id(page_id)
            self._back_up_old_image(journal, page_id)

    def reload(self) -> None:
        """回滚还原磁盘文件后重开句柄并重新扫描页数与空闲页。"""
        handle = self._require_open()
        handle.close()
        self._file = None
        self._page_count = 0
        self._free_pages.clear()
        self._open_file()

    def read_page(self, page_id: int) -> bytes:
        """读取指定活跃页的 4096 字节数据。"""
        handle = self._require_open()
        self._check_page_id(page_id)
        if page_id in self._free_pages:
            raise DatabaseError(f"Cannot read deallocated page {page_id}")
        handle.seek(page_id * PAGE_SIZE)
        data = handle.read(PAGE_SIZE)
        self.read_count += 1
        return data

    def write_page(self, page_id: int, page_data: bytes | bytearray) -> None:
        """将 4096 字节数据写回指定活跃页。"""
        handle = self._require_open()
        self._check_page_id(page_id)
        if not isinstance(page_data, (bytes, bytearray, memoryview)) or len(page_data) != PAGE_SIZE:
            raise DatabaseError(f"Page data must be exactly {PAGE_SIZE} bytes")
        if page_id in self._free_pages:
            raise DatabaseError(f"Cannot write to deallocated page {page_id}")
        self._write_raw(handle, page_id, page_data)
        self.write_count += 1

    def allocate_page(self) -> int:
        """分配一页：优先复用最小空闲页号，否则在文件末尾追加新页。"""
        handle = self._require_open()
        if self._free_pages:
            page_id = min(self._free_pages)
            self._free_pages.remove(page_id)
            self._write_raw(handle, page_id, _ZERO_PAGE)
        else:
            page_id = self._page_count
            # 先写盘（让日志记录扩展前的原页数），再递增 _page_count
            self._write_raw(handle, page_id, _ZERO_PAGE)
            self._page_count += 1
        self.alloc_count += 1
        return page_id

    def deallocate_page(self, page_id: int) -> None:
        """释放一页：磁盘覆写全零并加入空闲集合等待复用。"""
        handle = self._require_open()
        self._check_page_id(page_id)
        if page_id in self._free_pages:
            raise DatabaseError(f"Page {page_id} is already deallocated")
        self._write_raw(handle, page_id, _ZERO_PAGE)
        self._free_pages.add(page_id)
        self.dealloc_count += 1

    def stats(self) -> dict[str, int]:
        return {
            "file_size_bytes": 0 if self._deleted else self._page_count * PAGE_SIZE,
            "total_pages": self._page_count,
            "free_pages": len(self._free_pages),
            "active_pages": self._page_count - len(self._free_pages),
            "read_count": self.read_count,
            "write_count": self.write_count,
            "alloc_count": self.alloc_count,
            "dealloc_count": self.dealloc_count,
        }

    def sync(self) -> None:
        """强制刷盘（fsync）。"""
        handle = self._require_open()
        handle.flush()
        os.fsync(handle.fileno())

    def close(self) -> None:
        if self._closed:
            return
        if self._file is not None and not self._file.closed:
            self._file.flush()
            self._file.close()
        self._file = None
        self._closed = True

    def delete_file(self) -> None:
        """先关闭句柄再删文件（兼容 Windows 文件锁）。"""
        self.close()
        self.file_path.unlink(missing_ok=True)
        self._deleted = True

    def __enter__(self) -> DiskManager:
        self._require_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
