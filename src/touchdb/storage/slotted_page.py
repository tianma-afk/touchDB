"""4KB 定长槽页（Slotted Page / NSM 布局）。

页面总大小固定为 4096 字节，由三部分组成：
+------------------------------------------------------------------+
| Page Header (16B, 偏移 0..16)                                     |
+------------------------------------------------------------------+
| Slot Array (每个槽 4B: offset, length; 从偏移 16 向高地址生长)       |
+------------------------------------------------------------------+
|                    Contiguous Free Space                         |
+------------------------------------------------------------------+
| Tuple Data (真实记录字节; 从偏移 4096 向低地址逆向生长)              |
+------------------------------------------------------------------+
"""

from __future__ import annotations

from collections.abc import Iterator
import struct

from touchdb.errors import DatabaseError

PAGE_SIZE = 4096
INVALID_PAGE_ID = 0xFFFFFFFF

# 页头布局（16 字节，小端序）：
#   0..4   page_id           (uint32) 当前页号
#   4..8   next_page_id      (uint32) 链表下一页号，0xFFFFFFFF 表示末尾
#   8..10  slot_count        (uint16) 槽位总数（包含已删除槽位）
#   10..12 free_space_offset (uint16) 数据区最低字节偏移，初始为 4096
#   12..14 live_count        (uint16) 当前存活记录数
#   14..16 flags             (uint16) 保留标志位，默认 0
HEADER_FORMAT = "<IIHHHH"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)

# 槽位布局（4 字节，小端序）：
#   0..2 offset (uint16) 记录起始字节偏移
#   2..4 length (uint16) 记录字节长度；(0, 0) 表示已删除/可复用的空槽位
SLOT_FORMAT = "<HH"
SLOT_SIZE = struct.calcsize(SLOT_FORMAT)

MAX_RECORD_SIZE = PAGE_SIZE - HEADER_SIZE - SLOT_SIZE

_HEADER_STRUCT = struct.Struct(HEADER_FORMAT)
_SLOT_STRUCT = struct.Struct(SLOT_FORMAT)


def _validate_uint32(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 0xFFFFFFFF):
        raise DatabaseError(f"{name} must be an unsigned 32-bit integer, got {value!r}")


def _validate_uint16(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 0xFFFF):
        raise DatabaseError(f"{name} must be an unsigned 16-bit integer, got {value!r}")


class SlottedPage:
    """管理单个 4KB NSM 槽页的内存缓冲与记录增删改查。"""

    def __init__(
        self,
        buffer: bytearray,
        page_id: int,
        next_page_id: int,
        slot_count: int,
        free_space_offset: int,
        live_count: int,
        flags: int,
    ) -> None:
        self._buffer = buffer
        self._page_id = page_id
        self._next_page_id = next_page_id
        self._slot_count = slot_count
        self._free_space_offset = free_space_offset
        self._live_count = live_count
        self._flags = flags

    @classmethod
    def create(
        cls,
        page_id: int,
        next_page_id: int = INVALID_PAGE_ID,
        flags: int = 0,
    ) -> SlottedPage:
        """初始化一个空白的 4KB 槽页并写入页头。"""
        _validate_uint32(page_id, "page_id")
        if page_id == INVALID_PAGE_ID:
            raise DatabaseError("page_id cannot be INVALID_PAGE_ID")
        _validate_uint32(next_page_id, "next_page_id")
        _validate_uint16(flags, "flags")

        buffer = bytearray(PAGE_SIZE)
        page = cls(
            buffer=buffer,
            page_id=page_id,
            next_page_id=next_page_id,
            slot_count=0,
            free_space_offset=PAGE_SIZE,
            live_count=0,
            flags=flags,
        )
        page._sync_header()
        return page

    @classmethod
    def from_bytes(cls, raw_bytes: bytes | bytearray) -> SlottedPage:
        """从 4096 字节原始页数据反序列化，并严格校验页头与槽位边界。"""
        if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
            raise DatabaseError("Page data must be bytes-like")
        if len(raw_bytes) != PAGE_SIZE:
            raise DatabaseError(
                f"SlottedPage requires exactly {PAGE_SIZE} bytes, got {len(raw_bytes)}"
            )

        buffer = bytearray(raw_bytes)
        page_id, next_page_id, slot_count, free_space_offset, live_count, flags = (
            _HEADER_STRUCT.unpack_from(buffer, 0)
        )

        slot_array_end = HEADER_SIZE + slot_count * SLOT_SIZE
        if free_space_offset > PAGE_SIZE or slot_array_end > free_space_offset:
            raise DatabaseError(
                "Corrupted slotted page header: slot array overlaps data area or exceeds page bounds"
            )
        if live_count > slot_count:
            raise DatabaseError(
                f"Corrupted slotted page header: live_count ({live_count}) > slot_count ({slot_count})"
            )

        intervals: list[tuple[int, int]] = []
        actual_live = 0
        for slot_id in range(slot_count):
            offset, length = _SLOT_STRUCT.unpack_from(buffer, HEADER_SIZE + slot_id * SLOT_SIZE)
            if length == 0:
                if offset != 0:
                    raise DatabaseError(
                        f"Corrupted empty slot {slot_id}: expected offset 0, got {offset}"
                    )
                continue
            if offset < free_space_offset or offset + length > PAGE_SIZE:
                raise DatabaseError(
                    f"Corrupted slot {slot_id}: range [{offset}, {offset + length}) out of bounds"
                )
            intervals.append((offset, offset + length))
            actual_live += 1

        if actual_live != live_count:
            raise DatabaseError(
                f"Corrupted slotted page header: live_count ({live_count}) != actual live slots ({actual_live})"
            )

        intervals.sort()
        for index in range(1, len(intervals)):
            if intervals[index - 1][1] > intervals[index][0]:
                raise DatabaseError("Corrupted slotted page: overlapping live record payloads")

        return cls(
            buffer=buffer,
            page_id=page_id,
            next_page_id=next_page_id,
            slot_count=slot_count,
            free_space_offset=free_space_offset,
            live_count=live_count,
            flags=flags,
        )

    def to_bytes(self) -> bytes:
        """导出当前页的 4096 字节完整镜像。"""
        return bytes(self._buffer)

    @property
    def page_id(self) -> int:
        return self._page_id

    @property
    def next_page_id(self) -> int:
        return self._next_page_id

    @next_page_id.setter
    def next_page_id(self, value: int) -> None:
        _validate_uint32(value, "next_page_id")
        self._next_page_id = value
        self._sync_header()

    @property
    def slot_count(self) -> int:
        return self._slot_count

    @property
    def live_count(self) -> int:
        return self._live_count

    @property
    def free_space_offset(self) -> int:
        return self._free_space_offset

    @property
    def flags(self) -> int:
        return self._flags

    def _sync_header(self) -> None:
        _HEADER_STRUCT.pack_into(
            self._buffer,
            0,
            self._page_id,
            self._next_page_id,
            self._slot_count,
            self._free_space_offset,
            self._live_count,
            self._flags,
        )

    def _read_slot(self, slot_id: int) -> tuple[int, int]:
        return _SLOT_STRUCT.unpack_from(self._buffer, HEADER_SIZE + slot_id * SLOT_SIZE)

    def _write_slot(self, slot_id: int, offset: int, length: int) -> None:
        _SLOT_STRUCT.pack_into(self._buffer, HEADER_SIZE + slot_id * SLOT_SIZE, offset, length)

    def _validate_slot_id(self, slot_id: int) -> None:
        if isinstance(slot_id, bool) or not isinstance(slot_id, int) or not (0 <= slot_id < self._slot_count):
            raise DatabaseError(
                f"Slot ID {slot_id!r} out of range [0, {self._slot_count})"
            )

    def _validate_record(self, record: bytes) -> int:
        if not isinstance(record, (bytes, bytearray, memoryview)):
            raise DatabaseError("Record must be bytes-like")
        record_len = len(record)
        if record_len == 0:
            raise DatabaseError("Record cannot be empty")
        if record_len > MAX_RECORD_SIZE:
            raise DatabaseError(
                f"Record size {record_len} exceeds max page record size {MAX_RECORD_SIZE}"
            )
        return record_len

    def _find_empty_slot(self) -> int | None:
        for slot_id in range(self._slot_count):
            _, length = self._read_slot(slot_id)
            if length == 0:
                return slot_id
        return None

    def _live_data_bytes(self) -> int:
        total = 0
        for slot_id in range(self._slot_count):
            _, length = self._read_slot(slot_id)
            total += length
        return total

    def contiguous_free_space(self) -> int:
        """返回槽位数组结尾到元组数据区起点之间的连续空闲字节数。"""
        slot_array_end = HEADER_SIZE + self._slot_count * SLOT_SIZE
        return self._free_space_offset - slot_array_end

    def total_free_space(self) -> int:
        """返回包含已删除记录碎片在内的总空闲字节数（即碎片整理后可得的连续空闲空间）。"""
        slot_array_end = HEADER_SIZE + self._slot_count * SLOT_SIZE
        return PAGE_SIZE - slot_array_end - self._live_data_bytes()

    def insert_record(self, record: bytes) -> int | None:
        """向页中插入记录并返回 slot_id；优先复用空槽，必要时碎片整理；页满返回 None。"""
        record_len = self._validate_record(record)

        reusable_slot_id = self._find_empty_slot()
        required_bytes = record_len if reusable_slot_id is not None else record_len + SLOT_SIZE

        if self.contiguous_free_space() < required_bytes:
            if self.total_free_space() < required_bytes:
                return None
            self.compact()

        new_offset = self._free_space_offset - record_len
        self._buffer[new_offset : self._free_space_offset] = record
        self._free_space_offset = new_offset

        if reusable_slot_id is not None:
            target_slot_id = reusable_slot_id
        else:
            target_slot_id = self._slot_count
            self._slot_count += 1

        self._write_slot(target_slot_id, new_offset, record_len)
        self._live_count += 1
        self._sync_header()
        return target_slot_id

    def get_record(self, slot_id: int) -> bytes | None:
        """按槽位下标读取记录；越界抛出 DatabaseError，已删除槽位返回 None。"""
        self._validate_slot_id(slot_id)
        offset, length = self._read_slot(slot_id)
        if length == 0:
            return None
        return bytes(self._buffer[offset : offset + length])

    def delete_record(self, slot_id: int) -> bool:
        """删除指定槽位记录；已删除返回 False，否则清零槽位并更新存活计数返回 True。"""
        self._validate_slot_id(slot_id)
        offset, length = self._read_slot(slot_id)
        if length == 0:
            return False
        self._write_slot(slot_id, 0, 0)
        self._buffer[offset : offset + length] = b"\x00" * length
        self._live_count -= 1
        self._sync_header()
        return True

    def update_record(self, slot_id: int, new_record: bytes) -> bool:
        """原地或页内搬迁更新记录并保持 slot_id 不变；页内放不下则完整恢复并返回 False。"""
        self._validate_slot_id(slot_id)
        new_len = self._validate_record(new_record)

        old_offset, old_len = self._read_slot(slot_id)
        if old_len == 0:
            raise DatabaseError(f"Slot {slot_id} is deleted and cannot be updated")

        if new_len <= old_len:
            self._buffer[old_offset : old_offset + new_len] = new_record
            if new_len < old_len:
                self._buffer[old_offset + new_len : old_offset + old_len] = b"\x00" * (
                    old_len - new_len
                )
            self._write_slot(slot_id, old_offset, new_len)
            return True

        # 仅当释放旧记录并整理碎片后总空间仍不够时，直接返回 False，不触碰页内数据
        if new_len > self.total_free_space() + old_len:
            return False

        if self.contiguous_free_space() >= new_len:
            new_offset = self._free_space_offset - new_len
            self._buffer[new_offset : self._free_space_offset] = new_record
            self._buffer[old_offset : old_offset + old_len] = b"\x00" * old_len
            self._free_space_offset = new_offset
            self._write_slot(slot_id, new_offset, new_len)
            self._sync_header()
            return True

        backup_buffer = bytearray(self._buffer)
        backup_free_offset = self._free_space_offset
        backup_live_count = self._live_count
        try:
            self._write_slot(slot_id, 0, 0)
            self._buffer[old_offset : old_offset + old_len] = b"\x00" * old_len
            self._live_count -= 1
            self.compact()
            if self.contiguous_free_space() < new_len:
                self._buffer[:] = backup_buffer
                self._free_space_offset = backup_free_offset
                self._live_count = backup_live_count
                return False
            new_offset = self._free_space_offset - new_len
            self._buffer[new_offset : self._free_space_offset] = new_record
            self._free_space_offset = new_offset
            self._write_slot(slot_id, new_offset, new_len)
            self._live_count += 1
            self._sync_header()
            return True
        except Exception:
            self._buffer[:] = backup_buffer
            self._free_space_offset = backup_free_offset
            self._live_count = backup_live_count
            raise

    def compact(self) -> None:
        """碎片整理：保持所有 slot_id 下标不变，将存活记录紧贴页尾重新紧密排列。"""
        live_records: list[tuple[int, bytes]] = []
        for slot_id in range(self._slot_count):
            offset, length = self._read_slot(slot_id)
            if length > 0:
                live_records.append((slot_id, bytes(self._buffer[offset : offset + length])))

        slot_array_end = HEADER_SIZE + self._slot_count * SLOT_SIZE
        write_cursor = PAGE_SIZE
        for slot_id, record in live_records:
            write_cursor -= len(record)
            self._buffer[write_cursor : write_cursor + len(record)] = record
            self._write_slot(slot_id, write_cursor, len(record))

        if write_cursor > slot_array_end:
            self._buffer[slot_array_end:write_cursor] = b"\x00" * (
                write_cursor - slot_array_end
            )

        self._free_space_offset = write_cursor
        self._sync_header()

    def iter_records(self) -> Iterator[tuple[int, bytes]]:
        """按槽位下标顺序遍历并返回所有存活记录 (slot_id, record)。"""
        for slot_id in range(self._slot_count):
            offset, length = self._read_slot(slot_id)
            if length > 0:
                yield slot_id, bytes(self._buffer[offset : offset + length])

    def page_stats(self) -> dict[str, int | float]:
        """返回当前页的空间使用与链表统计信息。"""
        slot_array_end = HEADER_SIZE + self._slot_count * SLOT_SIZE
        live_data_bytes = self._live_data_bytes()
        free_bytes = PAGE_SIZE - slot_array_end - live_data_bytes
        contiguous_free_bytes = self._free_space_offset - slot_array_end
        fragment_bytes = free_bytes - contiguous_free_bytes
        used_bytes = PAGE_SIZE - free_bytes
        return {
            "page_id": self._page_id,
            "next_page_id": self._next_page_id,
            "slot_count": self._slot_count,
            "live_count": self._live_count,
            "free_space_offset": self._free_space_offset,
            "used_bytes": used_bytes,
            "free_bytes": free_bytes,
            "contiguous_free_bytes": contiguous_free_bytes,
            "fragment_bytes": fragment_bytes,
            "live_data_bytes": live_data_bytes,
            "utilization": round(used_bytes / PAGE_SIZE, 4),
        }
