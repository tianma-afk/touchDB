"""回滚日志（Undo Journal）：类似 SQLite 的写前日志，保障事务原子性与崩溃恢复。

工作方式：
1. 覆盖任意数据页前，先将该文件事务开始时的页数及该页 4KB 旧镜像写入 touchdb.journal 并落盘。
2. 提交：把所有脏页旧镜像备份完并落盘 -> 写回数据页并 fsync -> 删除日志文件（删除瞬间即为提交点）。
3. 回滚 / 启动崩溃恢复：按日志把旧镜像写回原位、截断事务期间新增的页，最后删掉日志文件。

二进制格式（小端序）：
- 文件头：魔数 b"TDBJ"(4B) + 版本号(uint32)
- 每条记录：类型(1B) + 负载长度(uint32) + 负载 + CRC32(uint32)
  - 类型 1（原文件页数）：page_count(4B) + 文件名(UTF-8)
  - 类型 2（页旧镜像）  ：page_id(4B) + 4096B 旧镜像 + 文件名(UTF-8)
"""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import struct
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
_MAX_PAYLOAD_SIZE = 64 * 1024


class UndoJournal:
    """单事务回滚日志：记录本事务首次改动文件前的页数与每页旧镜像。"""

    def __init__(self, data_dir: Path | str, durable: bool = True) -> None:
        self.journal_path = Path(data_dir) / JOURNAL_FILE_NAME
        self._durable = durable
        self._file: BinaryIO | None = None
        self._original_page_counts: dict[str, int] = {}
        self._recorded_pages: set[tuple[str, int]] = set()
        self._has_unsynced = False

    @property
    def is_active(self) -> bool:
        return self._file is not None

    def _require_file(self) -> BinaryIO:
        if self._file is None:
            raise DatabaseError("No active transaction in the journal")
        return self._file

    def _append_record(self, record_type: int, payload: bytes) -> None:
        head = _RECORD_HEAD.pack(record_type, len(payload))
        crc = zlib.crc32(head + payload)
        self._require_file().write(head + payload + _UINT32.pack(crc))
        self._has_unsynced = True

    def begin(self) -> None:
        """开启事务：以独占方式创建日志并写入文件头（若已有未恢复日志则报错）。"""
        if self.is_active:
            raise DatabaseError("A transaction is already active in the journal")
        try:
            self._file = self.journal_path.open("xb")
        except FileExistsError as error:
            raise DatabaseError(
                f"Journal file '{self.journal_path}' already exists; recover first"
            ) from error
        except OSError as error:
            raise DatabaseError(f"Failed to create journal: {error}") from error

        self._file.write(_FILE_HEADER.pack(JOURNAL_MAGIC, JOURNAL_VERSION))
        self._file.flush()

    def record_file_size(self, file_name: str, page_count: int) -> None:
        """记录某表文件在事务开始前的总页数（每个文件每事务只记一次）。"""
        self._require_file()
        if file_name in self._original_page_counts:
            return
        self._append_record(RECORD_FILE_SIZE, _UINT32.pack(page_count) + file_name.encode("utf-8"))
        self._original_page_counts[file_name] = page_count

    def original_page_count(self, file_name: str) -> int | None:
        return self._original_page_counts.get(file_name)

    def has_page(self, file_name: str, page_id: int) -> bool:
        return (file_name, page_id) in self._recorded_pages

    def record_page(self, file_name: str, page_id: int, image: bytes | bytearray) -> None:
        """备份一页被覆盖前的 4KB 旧镜像（每页每事务只记一次）。"""
        self._require_file()
        if len(image) != PAGE_SIZE:
            raise DatabaseError(f"Page image must be {PAGE_SIZE} bytes, got {len(image)}")
        if (file_name, page_id) in self._recorded_pages:
            return
        payload = _UINT32.pack(page_id) + bytes(image) + file_name.encode("utf-8")
        self._append_record(RECORD_PAGE_IMAGE, payload)
        self._recorded_pages.add((file_name, page_id))

    def make_durable(self) -> None:
        """把尚未落盘的日志记录刷到磁盘。"""
        journal_file = self._require_file()
        if not self._has_unsynced:
            return
        journal_file.flush()
        if self._durable:
            os.fsync(journal_file.fileno())
        self._has_unsynced = False

    def close(self) -> None:
        """关闭句柄并清空内存状态，但保留磁盘日志文件（供崩溃恢复测试或重启恢复）。"""
        journal_file = self._file
        self._file = None
        self._original_page_counts.clear()
        self._recorded_pages.clear()
        self._has_unsynced = False
        if journal_file is not None:
            journal_file.close()

    def finish(self) -> None:
        """结束事务：关闭句柄并删除日志文件（提交点或回滚收尾）。"""
        try:
            self.close()
        finally:
            try:
                self.journal_path.unlink(missing_ok=True)
            except OSError as error:
                raise DatabaseError(f"Failed to delete journal: {error}") from error


def _iter_valid_records(journal_file: BinaryIO) -> Iterator[tuple[int, bytes]]:
    """逐条校验并产出合法日志记录；遇到损坏头、半条记录或 CRC 不匹配即安全停止。"""
    if journal_file.read(_FILE_HEADER.size) != _FILE_HEADER.pack(JOURNAL_MAGIC, JOURNAL_VERSION):
        return
    while True:
        head = journal_file.read(_RECORD_HEAD.size)
        if len(head) < _RECORD_HEAD.size:
            return
        record_type, payload_len = _RECORD_HEAD.unpack(head)
        if payload_len > _MAX_PAYLOAD_SIZE:
            return
        body = journal_file.read(payload_len + _UINT32.size)
        if len(body) < payload_len + _UINT32.size:
            return
        payload = body[:payload_len]
        (expected_crc,) = _UINT32.unpack(body[payload_len:])
        if zlib.crc32(head + payload) != expected_crc:
            return
        yield record_type, payload


def restore_from_journal(data_dir: Path | str, durable: bool = True) -> int:
    """按回滚日志还原数据文件：旧页写回原位，文件截断回事务开始时的页数，返回还原页数。"""
    data_dir = Path(data_dir)
    journal_path = data_dir / JOURNAL_FILE_NAME
    if not journal_path.exists():
        return 0

    open_files: dict[str, BinaryIO] = {}
    original_page_counts: dict[str, int] = {}
    restored_pages = 0

    def get_data_file(file_name: str) -> BinaryIO | None:
        if file_name not in open_files:
            path = data_dir / file_name
            if not path.exists():
                return None
            open_files[file_name] = path.open("r+b")
        return open_files[file_name]

    try:
        with journal_path.open("rb") as journal_file:
            for record_type, payload in _iter_valid_records(journal_file):
                if record_type == RECORD_FILE_SIZE:
                    (page_count,) = _UINT32.unpack_from(payload)
                    file_name = payload[_UINT32.size :].decode("utf-8")
                    original_page_counts.setdefault(file_name, page_count)
                elif record_type == RECORD_PAGE_IMAGE:
                    image_end = _UINT32.size + PAGE_SIZE
                    (page_id,) = _UINT32.unpack_from(payload)
                    image = payload[_UINT32.size : image_end]
                    file_name = payload[image_end:].decode("utf-8")
                    target = get_data_file(file_name)
                    if target is not None:
                        target.seek(page_id * PAGE_SIZE)
                        target.write(image)
                        restored_pages += 1

        # 截断事务期间新追加的页
        for file_name, page_count in original_page_counts.items():
            target = get_data_file(file_name)
            if target is not None:
                target_size = page_count * PAGE_SIZE
                target.seek(0, os.SEEK_END)
                if target.tell() > target_size:
                    target.truncate(target_size)

        # 还原结果先刷盘再结束，防止删掉日志后断电导致数据未落盘
        for target in open_files.values():
            target.flush()
            if durable:
                os.fsync(target.fileno())
    except OSError as error:
        raise DatabaseError(f"Failed to restore from journal: {error}") from error
    finally:
        for target in open_files.values():
            target.close()

    return restored_pages
