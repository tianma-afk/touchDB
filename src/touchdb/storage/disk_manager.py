"""页式磁盘管理器（Disk Manager）。

管理单张表对应的二进制 `.tdb` 页文件，按固定 4096 字节（PAGE_SIZE）切分磁盘页：
- 页号从 0 开始顺序编号，页 i 位于文件偏移 `i * PAGE_SIZE`。
- 约定空闲页（新分配未写入或已释放）在磁盘上以全零页 `b"\x00" * PAGE_SIZE` 表示；
  由于合法的 SlottedPage 页头中 free_space_offset >= 16，重新打开文件时若发现某页
  前 16 字节或整页全零，即可确定其并非有效槽页头并自动恢复为空闲页，实现跨重启回收。
- 可以挂接回滚日志（见 journal.py）：事务进行中，覆盖已有页之前先把旧镜像记进日志并落盘。
"""

from __future__ import annotations

import heapq
import os
from pathlib import Path
from typing import BinaryIO

from touchdb.errors import DatabaseError
from touchdb.storage.journal import UndoJournal
from touchdb.storage.slotted_page import HEADER_SIZE, PAGE_SIZE

_ZERO_HEADER = b"\x00" * HEADER_SIZE
_ZERO_PAGE = b"\x00" * PAGE_SIZE


class DiskManager:
    """管理表二进制 `.tdb` 文件的定长页读写、分配、释放与统计。"""

    def __init__(self, file_path: Path | str) -> None:
        if not isinstance(file_path, (str, Path)) or (
            isinstance(file_path, str) and not file_path.strip()
        ):
            raise DatabaseError(f"Invalid database file path: {file_path!r}")

        self._file_path = Path(file_path)
        self._file: BinaryIO | None = None
        self._closed = False
        self._deleted = False
        self._page_count = 0
        self._free_pages: set[int] = set()
        self._free_heap: list[int] = []
        self._journal: UndoJournal | None = None

        self.read_count: int = 0
        self.write_count: int = 0
        self.alloc_count: int = 0
        self.dealloc_count: int = 0

        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise DatabaseError(
                f"Failed to create directory for '{self._file_path}': {error}"
            ) from error

        self._open_file()

    def _open_file(self) -> None:
        if self._file_path.exists():
            if self._file_path.is_dir():
                raise DatabaseError(f"Database path is a directory: {self._file_path}")
            try:
                file_size = self._file_path.stat().st_size
            except OSError as error:
                raise DatabaseError(
                    f"Failed to inspect database file '{self._file_path}': {error}"
                ) from error
            if file_size % PAGE_SIZE != 0:
                raise DatabaseError(
                    f"Corrupted database file '{self._file_path}': size {file_size} "
                    f"is not a multiple of PAGE_SIZE ({PAGE_SIZE})"
                )
            try:
                self._file = self._file_path.open("r+b")
                self._page_count = file_size // PAGE_SIZE
                self._scan_free_pages()
            except Exception as error:
                self.close()
                if isinstance(error, DatabaseError):
                    raise
                raise DatabaseError(
                    f"Failed to open database file '{self._file_path}': {error}"
                ) from error
        else:
            try:
                self._file = self._file_path.open("w+b")
            except OSError as error:
                raise DatabaseError(
                    f"Failed to create database file '{self._file_path}': {error}"
                ) from error
            self._page_count = 0

    def _scan_free_pages(self) -> None:
        handle = self._ensure_open()
        handle.seek(0)
        for page_id in range(self._page_count):
            page_bytes = handle.read(PAGE_SIZE)
            if len(page_bytes) != PAGE_SIZE:
                raise DatabaseError(
                    f"Unexpected EOF while scanning page {page_id} in '{self._file_path}'"
                )
            # 约定全零页或前 16 字节页头全零均为未使用的空闲页
            if page_bytes[:HEADER_SIZE] == _ZERO_HEADER or page_bytes == _ZERO_PAGE:
                self._free_pages.add(page_id)
                heapq.heappush(self._free_heap, page_id)

    def _ensure_open(self) -> BinaryIO:
        if self._closed or self._file is None:
            raise DatabaseError(f"DiskManager for '{self._file_path}' is already closed")
        return self._file

    def _validate_page_id(self, page_id: int) -> None:
        if isinstance(page_id, bool) or not isinstance(page_id, int):
            raise DatabaseError(f"page_id must be an integer, got {page_id!r}")
        if not (0 <= page_id < self._page_count):
            raise DatabaseError(
                f"Page ID {page_id} out of bounds [0, {self._page_count})"
            )

    def _read_raw_page(self, handle: BinaryIO, page_id: int) -> bytes:
        try:
            handle.seek(page_id * PAGE_SIZE)
            data = handle.read(PAGE_SIZE)
        except OSError as error:
            raise DatabaseError(
                f"Failed to read page {page_id} from '{self._file_path}': {error}"
            ) from error

        if len(data) != PAGE_SIZE:
            raise DatabaseError(
                f"Incomplete read for page {page_id}: expected {PAGE_SIZE} bytes, got {len(data)}"
            )
        return data

    def _active_journal(self) -> UndoJournal | None:
        """返回进行中事务的日志；没挂日志或事务还没开始时返回 None。"""
        if self._journal is not None and self._journal.is_active:
            return self._journal
        return None

    def _back_up_old_image(self, journal: UndoJournal, page_id: int) -> None:
        """记下文件原本的页数，并把事务开始前就存在的页的旧镜像记进日志（每页只记一次）。"""
        file_name = self._file_path.name
        # 本事务第一次改动这个文件之前页数不会变，所以此时的页数就是事务开始时的页数
        journal.record_file_size(file_name, self._page_count)
        original_page_count = journal.original_page_count(file_name)
        # 事务开始后才新增的页，回滚时整页截掉，不需要旧镜像
        if page_id >= original_page_count or journal.has_page(file_name, page_id):
            return
        old_image = self._read_raw_page(self._ensure_open(), page_id)
        journal.record_page(file_name, page_id, old_image)

    def _write_raw_page(self, handle: BinaryIO, page_id: int, page_bytes: bytes | bytearray | memoryview) -> None:
        # 写前日志：旧镜像必须先记进日志并落盘，之后才能覆盖数据页。
        # 批量场景由提交流程先统一备份再落盘一次，这里发现还有没落盘的记录时兜底落盘。
        journal = self._active_journal()
        if journal is not None:
            self._back_up_old_image(journal, page_id)
            journal.make_durable()

        try:
            handle.seek(page_id * PAGE_SIZE)
            written = handle.write(page_bytes)
            if written != PAGE_SIZE:
                raise DatabaseError(
                    f"Short write on page {page_id}: expected {PAGE_SIZE} bytes, wrote {written}"
                )
            handle.flush()
        except OSError as error:
            raise DatabaseError(
                f"Failed to write page {page_id} to '{self._file_path}': {error}"
            ) from error

    @property
    def file_path(self) -> Path:
        return self._file_path

    @property
    def page_count(self) -> int:
        return self._page_count

    @property
    def free_pages(self) -> set[int]:
        return set(self._free_pages)

    def attach_journal(self, journal: UndoJournal) -> None:
        """挂上回滚日志；日志按文件名定位数据文件，所以日志要和本文件放在同一个目录。"""
        self._journal = journal

    def journal_page(self, page_id: int) -> None:
        """只把已有页的旧镜像备份进日志、不写数据页，供提交流程批量备份；没有进行中的事务时什么都不做。"""
        self._ensure_open()
        journal = self._active_journal()
        if journal is not None:
            self._validate_page_id(page_id)
            self._back_up_old_image(journal, page_id)

    def reload(self) -> None:
        """重新打开文件并重读页数、重扫空闲页；数据文件被日志还原之后调用。"""
        handle = self._ensure_open()
        if not self._file_path.exists():
            raise DatabaseError(f"Database file '{self._file_path}' no longer exists")

        # 旧句柄的读缓冲里可能还是还原之前的内容，所以关掉重开，不能只重新计算页数
        handle.close()
        self._file = None
        self._page_count = 0
        self._free_pages.clear()
        self._free_heap.clear()
        self._open_file()

    def read_page(self, page_id: int) -> bytes:
        """读取指定页号的完整 4096 字节数据。"""
        handle = self._ensure_open()
        self._validate_page_id(page_id)
        if page_id in self._free_pages:
            raise DatabaseError(f"Cannot read deallocated page {page_id}")

        data = self._read_raw_page(handle, page_id)
        self.read_count += 1
        return data

    def write_page(self, page_id: int, page_data: bytes | bytearray) -> None:
        """将 4096 字节数据写入指定活跃页并刷新缓冲区。"""
        handle = self._ensure_open()
        self._validate_page_id(page_id)
        if not isinstance(page_data, (bytes, bytearray, memoryview)):
            raise DatabaseError("page_data must be bytes or bytearray")
        if len(page_data) != PAGE_SIZE:
            raise DatabaseError(
                f"Page data must be exactly {PAGE_SIZE} bytes, got {len(page_data)}"
            )
        if page_id in self._free_pages:
            raise DatabaseError(f"Cannot write to deallocated page {page_id}")

        self._write_raw_page(handle, page_id, page_data)
        self.write_count += 1

    def allocate_page(self) -> int:
        """分配一个可用页号：优先复用最小空闲页号，否则在文件末尾追加新页。"""
        handle = self._ensure_open()

        reused_page_id: int | None = None
        while self._free_heap:
            candidate = heapq.heappop(self._free_heap)
            if candidate in self._free_pages:
                self._free_pages.remove(candidate)
                reused_page_id = candidate
                break

        if reused_page_id is not None:
            self._write_raw_page(handle, reused_page_id, _ZERO_PAGE)
            self.alloc_count += 1
            return reused_page_id

        new_page_id = self._page_count
        self._write_raw_page(handle, new_page_id, _ZERO_PAGE)
        self._page_count += 1
        self.alloc_count += 1
        return new_page_id

    def deallocate_page(self, page_id: int) -> None:
        """释放指定页：在磁盘上覆写全零并加入空闲页集合等待复用。"""
        handle = self._ensure_open()
        self._validate_page_id(page_id)
        if page_id in self._free_pages:
            raise DatabaseError(f"Page {page_id} is already deallocated")

        self._write_raw_page(handle, page_id, _ZERO_PAGE)
        self._free_pages.add(page_id)
        heapq.heappush(self._free_heap, page_id)
        self.dealloc_count += 1

    def num_pages(self) -> int:
        """返回文件当前总页数（含空闲页）。"""
        return self._page_count

    def free_page_count(self) -> int:
        """返回当前可复用的空闲页数量。"""
        return len(self._free_pages)

    def active_page_count(self) -> int:
        """返回当前正在使用的活跃页数量。"""
        return self._page_count - len(self._free_pages)

    def stats(self) -> dict[str, int]:
        """返回磁盘文件规模与读写分配统计信息。"""
        file_size_bytes = 0 if self._deleted else self._page_count * PAGE_SIZE
        return {
            "file_size_bytes": file_size_bytes,
            "total_pages": self._page_count,
            "free_pages": len(self._free_pages),
            "active_pages": self.active_page_count(),
            "read_count": self.read_count,
            "write_count": self.write_count,
            "alloc_count": self.alloc_count,
            "dealloc_count": self.dealloc_count,
        }

    def sync(self) -> None:
        """将文件缓冲区强制刷写至操作系统磁盘。"""
        handle = self._ensure_open()
        try:
            handle.flush()
            os.fsync(handle.fileno())
        except OSError as error:
            raise DatabaseError(
                f"Failed to sync database file '{self._file_path}': {error}"
            ) from error

    def close(self) -> None:
        """幂等关闭底层文件句柄。"""
        if self._closed:
            return
        if self._file is not None:
            try:
                if not self._file.closed:
                    self._file.flush()
            finally:
                self._file.close()
                self._file = None
        self._closed = True

    def delete_file(self) -> None:
        """先关闭句柄再删除 `.tdb` 文件，避免 Windows 文件锁报错。"""
        self.close()
        try:
            self._file_path.unlink(missing_ok=True)
        except OSError as error:
            raise DatabaseError(
                f"Failed to delete database file '{self._file_path}': {error}"
            ) from error
        self._deleted = True

    def __enter__(self) -> DiskManager:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()
