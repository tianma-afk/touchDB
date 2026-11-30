"""页式磁盘管理器（Disk Manager）。

管理单张表对应的二进制 `.tdb` 页文件，按固定 4096 字节（PAGE_SIZE）切分磁盘页：
- 页号从 0 开始顺序编号，页 i 位于文件偏移 `i * PAGE_SIZE`。
- 约定空闲页（新分配未写入或已释放）在磁盘上以全零页 `b"\x00" * PAGE_SIZE` 表示；
  由于合法的 SlottedPage 页头中 free_space_offset >= 16，重新打开文件时若发现某页
  前 16 字节或整页全零，即可确定其并非有效槽页头并自动恢复为空闲页，实现跨重启回收。
"""

from __future__ import annotations

import heapq
import os
from pathlib import Path
from typing import BinaryIO

from touchdb.errors import DatabaseError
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

    def _write_raw_page(self, handle: BinaryIO, page_id: int, page_bytes: bytes | bytearray | memoryview) -> None:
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

    def read_page(self, page_id: int) -> bytes:
        """读取指定页号的完整 4096 字节数据。"""
        handle = self._ensure_open()
        self._validate_page_id(page_id)
        if page_id in self._free_pages:
            raise DatabaseError(f"Cannot read deallocated page {page_id}")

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
