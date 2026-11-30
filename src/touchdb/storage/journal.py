"""回滚日志（Undo Journal）：为事务提供原子提交、回滚和崩溃恢复。

做法类似 SQLite 的 rollback journal，属于写前日志的一种：
- 事务内某个数据页第一次要被覆盖之前，先把它在数据文件里的旧镜像追加到日志并 fsync，
  之后才允许覆盖数据页。这样缓冲池什么时候淘汰脏页都不怕，崩溃后用旧镜像就能还原。
- 提交：先把所有脏页的旧镜像备份进日志并落盘，再写数据页并 fsync 数据文件，
  最后删除日志文件；删除日志就是提交点。
- 回滚和崩溃恢复：把旧镜像写回数据文件，数据文件截断回事务开始时的页数，最后删除日志。

日志文件 `data_dir/touchdb.journal` 的格式（整数均为小端序）：
    文件头：魔数 b"TDBJ"(4B) + 版本号(uint32)
    记录  ：类型(1B) + 负载长度(uint32) + 负载 + CRC32(uint32)，CRC 覆盖类型、长度和负载
      类型 1（文件页数）：负载 = 事务开始时的页数(uint32) + 数据文件名(UTF-8)
      类型 2（页旧镜像）：负载 = 页号(uint32) + 4096 字节旧镜像 + 数据文件名(UTF-8)
崩溃时日志末尾可能只写了半条记录，所以读取时遇到不完整或 CRC 不对的记录就停止：
写前日志保证这条记录对应的数据页还没有被改过，不需要还原。
日志按文件名（如 "students.tdb"）找数据文件，因此数据文件必须和日志放在同一个目录。
"""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import struct
import time
from typing import BinaryIO
import zlib

from touchdb.errors import DatabaseError
from touchdb.storage.slotted_page import PAGE_SIZE

JOURNAL_FILE_NAME = "touchdb.journal"
JOURNAL_MAGIC = b"TDBJ"
JOURNAL_VERSION = 1

RECORD_FILE_SIZE = 1
RECORD_PAGE_IMAGE = 2

_FILE_HEADER = struct.Struct("<4sI")
_RECORD_HEAD = struct.Struct("<BI")
_UINT32 = struct.Struct("<I")

# 一条记录的负载只有页号、一页镜像和文件名，远小于 64KB；长度字段超过它说明记录头已损坏
_MAX_PAYLOAD_SIZE = 64 * 1024

# Windows 下杀毒软件等可能短暂占用刚写完的日志文件，删除会因权限错误失败，所以重试几次
_DELETE_RETRY_COUNT = 5
_DELETE_RETRY_SECONDS = 0.05


def _check_file_name(file_name: str) -> None:
    if not isinstance(file_name, str) or not file_name:
        raise DatabaseError(f"Journal file name must be a non-empty string, got {file_name!r}")


def _check_uint32(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 0xFFFFFFFF):
        raise DatabaseError(f"{name} must be an unsigned 32-bit integer, got {value!r}")


class UndoJournal:
    """一个事务一个日志文件，记录数据页被覆盖之前的旧镜像，供回滚和崩溃恢复使用。"""

    def __init__(self, data_dir: Path | str, durable: bool = True) -> None:
        if not isinstance(durable, bool):
            raise DatabaseError(f"durable must be a boolean, got {durable!r}")

        self._journal_path = Path(data_dir) / JOURNAL_FILE_NAME
        self._durable = durable
        self._file: BinaryIO | None = None
        self._original_page_counts: dict[str, int] = {}
        self._recorded_pages: set[tuple[str, int]] = set()
        self._has_unsynced_records = False

    @property
    def journal_path(self) -> Path:
        return self._journal_path

    @property
    def is_active(self) -> bool:
        """是否有进行中的事务。"""
        return self._file is not None

    def _ensure_active(self) -> BinaryIO:
        if self._file is None:
            raise DatabaseError("No active transaction in the journal")
        return self._file

    def _write(self, data: bytes) -> None:
        try:
            self._ensure_active().write(data)
        except OSError as error:
            raise DatabaseError(
                f"Failed to write journal file '{self._journal_path}': {error}"
            ) from error

    def _flush(self) -> None:
        try:
            self._ensure_active().flush()
        except OSError as error:
            raise DatabaseError(
                f"Failed to flush journal file '{self._journal_path}': {error}"
            ) from error

    def _append_record(self, record_type: int, payload: bytes) -> None:
        record_head = _RECORD_HEAD.pack(record_type, len(payload))
        checksum = zlib.crc32(record_head + payload)
        self._write(record_head + payload + _UINT32.pack(checksum))
        self._has_unsynced_records = True

    def _delete_journal_file(self) -> None:
        for _retry_index in range(_DELETE_RETRY_COUNT):
            try:
                self._journal_path.unlink(missing_ok=True)
                return
            except PermissionError:
                time.sleep(_DELETE_RETRY_SECONDS)
            except OSError as error:
                raise DatabaseError(
                    f"Failed to delete journal file '{self._journal_path}': {error}"
                ) from error
        raise DatabaseError(
            f"Failed to delete journal file '{self._journal_path}': file is still in use"
        )

    def begin(self) -> None:
        """开始事务：新建日志文件并写入文件头。"""
        if self.is_active:
            raise DatabaseError("A transaction is already active in the journal")

        try:
            # 用 "xb" 只允许新建：遗留的旧日志里可能还有没恢复的数据，不能被覆盖
            journal_file = self._journal_path.open("xb")
        except FileExistsError as error:
            raise DatabaseError(
                f"Journal file '{self._journal_path}' already exists; "
                "recover the unfinished transaction first"
            ) from error
        except OSError as error:
            raise DatabaseError(
                f"Failed to create journal file '{self._journal_path}': {error}"
            ) from error

        self._file = journal_file
        try:
            self._write(_FILE_HEADER.pack(JOURNAL_MAGIC, JOURNAL_VERSION))
            self._flush()
        except DatabaseError:
            self.finish()
            raise

    def record_file_size(self, file_name: str, page_count: int) -> None:
        """记录事务开始时数据文件的页数，每个文件每个事务只记第一次，回滚时据此截断。"""
        self._ensure_active()
        _check_file_name(file_name)
        _check_uint32(page_count, "page_count")
        if file_name in self._original_page_counts:
            return

        self._append_record(
            RECORD_FILE_SIZE, _UINT32.pack(page_count) + file_name.encode("utf-8")
        )
        self._original_page_counts[file_name] = page_count

    def original_page_count(self, file_name: str) -> int | None:
        """返回事务开始时该文件的页数；本事务还没记录过这个文件时返回 None。"""
        return self._original_page_counts.get(file_name)

    def has_page(self, file_name: str, page_id: int) -> bool:
        """该页的旧镜像在本事务里是否已经记录过。"""
        return (file_name, page_id) in self._recorded_pages

    def record_page(self, file_name: str, page_id: int, image: bytes | bytearray) -> None:
        """记录一页被覆盖之前的旧镜像，每页每个事务只记第一次。"""
        self._ensure_active()
        _check_file_name(file_name)
        _check_uint32(page_id, "page_id")
        if len(image) != PAGE_SIZE:
            raise DatabaseError(
                f"Page image must be exactly {PAGE_SIZE} bytes, got {len(image)}"
            )
        if (file_name, page_id) in self._recorded_pages:
            return

        payload = _UINT32.pack(page_id) + bytes(image) + file_name.encode("utf-8")
        self._append_record(RECORD_PAGE_IMAGE, payload)
        self._recorded_pages.add((file_name, page_id))

    def make_durable(self) -> None:
        """把日志刷到磁盘（durable=False 时只刷到操作系统）；没有新记录时不重复刷。"""
        journal_file = self._ensure_active()
        if not self._has_unsynced_records:
            return

        self._flush()
        if self._durable:
            try:
                os.fsync(journal_file.fileno())
            except OSError as error:
                raise DatabaseError(
                    f"Failed to sync journal file '{self._journal_path}': {error}"
                ) from error
        self._has_unsynced_records = False

    def close(self) -> None:
        """关闭日志文件句柄并清空内存状态，但保留日志文件，留给下次启动的崩溃恢复。"""
        journal_file = self._file
        self._file = None
        self._original_page_counts.clear()
        self._recorded_pages.clear()
        self._has_unsynced_records = False
        if journal_file is None:
            return
        try:
            journal_file.close()
        except OSError as error:
            raise DatabaseError(
                f"Failed to close journal file '{self._journal_path}': {error}"
            ) from error

    def finish(self) -> None:
        """结束事务：先关闭句柄再删除日志文件，删除日志就是提交点（回滚时则是收尾）。"""
        try:
            self.close()
        finally:
            self._delete_journal_file()


def _iter_valid_records(journal_file: BinaryIO) -> Iterator[tuple[int, bytes]]:
    """依次产出日志里的合法记录 (类型, 负载)；文件头不对或遇到不完整、校验失败的记录就停止。"""
    if journal_file.read(_FILE_HEADER.size) != _FILE_HEADER.pack(
        JOURNAL_MAGIC, JOURNAL_VERSION
    ):
        return

    while True:
        record_head = journal_file.read(_RECORD_HEAD.size)
        if len(record_head) < _RECORD_HEAD.size:
            return
        record_type, payload_length = _RECORD_HEAD.unpack(record_head)
        if payload_length > _MAX_PAYLOAD_SIZE:
            return

        body = journal_file.read(payload_length + _UINT32.size)
        if len(body) < payload_length + _UINT32.size:
            return
        payload = body[:payload_length]
        (expected_checksum,) = _UINT32.unpack(body[payload_length:])
        if zlib.crc32(record_head + payload) != expected_checksum:
            return
        yield record_type, payload


def _decode_file_size(payload: bytes) -> tuple[str, int]:
    if len(payload) <= _UINT32.size:
        raise DatabaseError("Corrupted journal: file size record is too short")
    (page_count,) = _UINT32.unpack_from(payload)
    return payload[_UINT32.size :].decode("utf-8"), page_count


def _decode_page_image(payload: bytes) -> tuple[str, int, bytes]:
    image_end = _UINT32.size + PAGE_SIZE
    if len(payload) <= image_end:
        raise DatabaseError("Corrupted journal: page image record is too short")
    (page_id,) = _UINT32.unpack_from(payload)
    return payload[image_end:].decode("utf-8"), page_id, payload[_UINT32.size : image_end]


def _open_data_file(
    data_files: dict[str, BinaryIO], data_dir: Path, file_name: str
) -> BinaryIO | None:
    """按文件名打开数据文件（同一个文件只打开一次）；文件已经不存在就返回 None。"""
    if file_name not in data_files:
        data_path = data_dir / file_name
        if not data_path.exists():
            return None
        data_files[file_name] = data_path.open("r+b")
    return data_files[file_name]


def _replay_journal(
    journal_path: Path, data_dir: Path, data_files: dict[str, BinaryIO]
) -> tuple[int, dict[str, int]]:
    """顺序读日志：把页旧镜像写回数据文件，同时收集每个文件事务开始时的页数。"""
    restored_pages = 0
    original_page_counts: dict[str, int] = {}
    with journal_path.open("rb") as journal_file:
        for record_type, payload in _iter_valid_records(journal_file):
            if record_type == RECORD_FILE_SIZE:
                file_name, page_count = _decode_file_size(payload)
                original_page_counts.setdefault(file_name, page_count)
            elif record_type == RECORD_PAGE_IMAGE:
                file_name, page_id, image = _decode_page_image(payload)
                data_file = _open_data_file(data_files, data_dir, file_name)
                if data_file is not None:
                    data_file.seek(page_id * PAGE_SIZE)
                    data_file.write(image)
                    restored_pages += 1
    return restored_pages, original_page_counts


def _truncate_to_page_count(data_file: BinaryIO, page_count: int) -> None:
    """把数据文件截断到指定页数；文件本来就不比它长时不动。"""
    target_size = page_count * PAGE_SIZE
    data_file.seek(0, os.SEEK_END)
    if data_file.tell() > target_size:
        data_file.truncate(target_size)


def restore_from_journal(data_dir: Path | str, durable: bool = True) -> int:
    """按日志还原数据文件：旧镜像写回原位，文件截断回事务开始时的页数，返回还原的页数。"""
    data_dir = Path(data_dir)
    journal_path = data_dir / JOURNAL_FILE_NAME
    if not journal_path.exists():
        return 0

    data_files: dict[str, BinaryIO] = {}
    try:
        restored_pages, original_page_counts = _replay_journal(
            journal_path, data_dir, data_files
        )
        for file_name, page_count in original_page_counts.items():
            data_file = _open_data_file(data_files, data_dir, file_name)
            if data_file is not None:
                _truncate_to_page_count(data_file, page_count)

        # 还原结果要先落盘再删日志，否则断电后日志没了、数据页却还是改过的样子
        for data_file in data_files.values():
            data_file.flush()
            if durable:
                os.fsync(data_file.fileno())
    except OSError as error:
        raise DatabaseError(
            f"Failed to restore data files from '{journal_path}': {error}"
        ) from error
    finally:
        for data_file in data_files.values():
            data_file.close()
    return restored_pages
