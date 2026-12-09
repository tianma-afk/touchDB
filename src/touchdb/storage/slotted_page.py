"""4KB 定长槽页（Slotted Page / NSM 布局）。

页内结构（共 4096 字节）：
- [0..16)          页头：page_id, next_page_id, slot_count, free_space_offset, live_count, flags
- [16..16+4*n)     槽位数组（向高地址增长）：每项 4 字节 (offset, length)，(0, 0) 表示空槽
- 中间             连续空闲空间
- [free_offset..4096) 记录数据区（从页尾向低地址逆向增长）
"""

from __future__ import annotations

from collections.abc import Iterator
import struct

from touchdb.errors import DatabaseError

PAGE_SIZE = 4096
INVALID_PAGE_ID = 0xFFFFFFFF

HEADER_FORMAT = "<IIHHHH"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 16 字节
SLOT_FORMAT = "<HH"
SLOT_SIZE = struct.calcsize(SLOT_FORMAT)  # 4 字节
MAX_RECORD_SIZE = PAGE_SIZE - HEADER_SIZE - SLOT_SIZE  # 4076 字节

_HEADER = struct.Struct(HEADER_FORMAT)
_SLOT = struct.Struct(SLOT_FORMAT)


class SlottedPage:
    """管理单个 4KB 槽页的内存缓冲区及记录增删改查。"""

    def __init__(
        self,
        buffer: bytearray,
        page_id: int,
        next_page_id: int,
        slot_count: int,
        free_space_offset: int,
        live_count: int,
        flags: int = 0,
    ) -> None:
        self._buffer = buffer
        self.page_id = page_id
        self._next_page_id = next_page_id
        self.slot_count = slot_count
        self.free_space_offset = free_space_offset
        self.live_count = live_count
        self.flags = flags

    @classmethod
    def create(
        cls, page_id: int, next_page_id: int = INVALID_PAGE_ID, flags: int = 0
    ) -> SlottedPage:
        """创建空白 4KB 槽页并写入初始页头。"""
        if isinstance(page_id, bool) or not isinstance(page_id, int) or not (0 <= page_id < INVALID_PAGE_ID):
            raise DatabaseError(f"Invalid page_id: {page_id!r}")
        if isinstance(next_page_id, bool) or not isinstance(next_page_id, int) or not (0 <= next_page_id <= INVALID_PAGE_ID):
            raise DatabaseError(f"Invalid next_page_id: {next_page_id!r}")

        page = cls(bytearray(PAGE_SIZE), page_id, next_page_id, 0, PAGE_SIZE, 0, flags)
        page._sync_header()
        return page

    @classmethod
    def from_bytes(cls, raw_bytes: bytes | bytearray) -> SlottedPage:
        """从 4096 字节原始页数据反序列化，并做基本页头与槽位边界校验。"""
        if not isinstance(raw_bytes, (bytes, bytearray, memoryview)) or len(raw_bytes) != PAGE_SIZE:
            raise DatabaseError(f"SlottedPage requires exactly {PAGE_SIZE} bytes")

        buffer = bytearray(raw_bytes)
        page_id, next_page_id, slot_count, free_offset, live_count, flags = _HEADER.unpack_from(buffer, 0)
        slot_array_end = HEADER_SIZE + slot_count * SLOT_SIZE
        if free_offset > PAGE_SIZE or slot_array_end > free_offset or live_count > slot_count:
            raise DatabaseError("Corrupted slotted page header")

        actual_live = 0
        for slot_id in range(slot_count):
            offset, length = _SLOT.unpack_from(buffer, HEADER_SIZE + slot_id * SLOT_SIZE)
            if length == 0:
                if offset != 0:
                    raise DatabaseError(f"Corrupted empty slot {slot_id}")
                continue
            if offset < free_offset or offset + length > PAGE_SIZE:
                raise DatabaseError(f"Corrupted slot {slot_id}: out of bounds")
            actual_live += 1
        if actual_live != live_count:
            raise DatabaseError("Corrupted slotted page: live_count mismatch")

        return cls(buffer, page_id, next_page_id, slot_count, free_offset, live_count, flags)

    def to_bytes(self) -> bytes:
        return bytes(self._buffer)

    @property
    def next_page_id(self) -> int:
        return self._next_page_id

    @next_page_id.setter
    def next_page_id(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= INVALID_PAGE_ID):
            raise DatabaseError(f"Invalid next_page_id: {value!r}")
        self._next_page_id = value
        self._sync_header()

    def _sync_header(self) -> None:
        _HEADER.pack_into(
            self._buffer, 0,
            self.page_id, self._next_page_id, self.slot_count,
            self.free_space_offset, self.live_count, self.flags,
        )

    def _read_slot(self, slot_id: int) -> tuple[int, int]:
        return _SLOT.unpack_from(self._buffer, HEADER_SIZE + slot_id * SLOT_SIZE)

    def _write_slot(self, slot_id: int, offset: int, length: int) -> None:
        _SLOT.pack_into(self._buffer, HEADER_SIZE + slot_id * SLOT_SIZE, offset, length)

    def _check_slot_id(self, slot_id: int) -> None:
        if isinstance(slot_id, bool) or not isinstance(slot_id, int) or not (0 <= slot_id < self.slot_count):
            raise DatabaseError(f"Slot ID {slot_id!r} out of range [0, {self.slot_count})")

    def _check_record(self, record: bytes) -> int:
        if not isinstance(record, (bytes, bytearray, memoryview)):
            raise DatabaseError("Record must be bytes-like")
        if len(record) == 0 or len(record) > MAX_RECORD_SIZE:
            raise DatabaseError(f"Invalid record size {len(record)} (must be 1..{MAX_RECORD_SIZE})")
        return len(record)

    def _live_data_bytes(self) -> int:
        return sum(self._read_slot(i)[1] for i in range(self.slot_count))

    def contiguous_free_space(self) -> int:
        """槽数组末尾到数据区起点之间的连续空闲字节数。"""
        return self.free_space_offset - (HEADER_SIZE + self.slot_count * SLOT_SIZE)

    def total_free_space(self) -> int:
        """包含已删除记录碎片在内的总空闲字节数（碎片整理后可用空间）。"""
        return PAGE_SIZE - (HEADER_SIZE + self.slot_count * SLOT_SIZE) - self._live_data_bytes()

    def insert_record(self, record: bytes) -> int | None:
        """插入记录并返回 slot_id；优先复用空槽，连续空间不够时先碎片整理，页满返回 None。"""
        record_len = self._check_record(record)
        empty_slot = next((i for i in range(self.slot_count) if self._read_slot(i)[1] == 0), None)
        required = record_len if empty_slot is not None else record_len + SLOT_SIZE

        if self.contiguous_free_space() < required:
            if self.total_free_space() < required:
                return None
            self.compact()

        self.free_space_offset -= record_len
        self._buffer[self.free_space_offset : self.free_space_offset + record_len] = record
        if empty_slot is not None:
            slot_id = empty_slot
        else:
            slot_id = self.slot_count
            self.slot_count += 1

        self._write_slot(slot_id, self.free_space_offset, record_len)
        self.live_count += 1
        self._sync_header()
        return slot_id

    def get_record(self, slot_id: int) -> bytes | None:
        """读取指定槽位记录；已删除返回 None。"""
        self._check_slot_id(slot_id)
        offset, length = self._read_slot(slot_id)
        return None if length == 0 else bytes(self._buffer[offset : offset + length])

    def delete_record(self, slot_id: int) -> bool:
        """逻辑删除指定槽位（槽位清零，原数据区置零）；已删除返回 False。"""
        self._check_slot_id(slot_id)
        offset, length = self._read_slot(slot_id)
        if length == 0:
            return False
        self._write_slot(slot_id, 0, 0)
        self._buffer[offset : offset + length] = b"\x00" * length
        self.live_count -= 1
        self._sync_header()
        return True

    def update_record(self, slot_id: int, new_record: bytes) -> bool:
        """更新记录并保持 slot_id 不变：能原地写就原地写，否则页内搬迁/整理；放不下返回 False。"""
        self._check_slot_id(slot_id)
        new_len = self._check_record(new_record)
        old_offset, old_len = self._read_slot(slot_id)
        if old_len == 0:
            raise DatabaseError(f"Slot {slot_id} is deleted and cannot be updated")

        # 情况 1：新记录不长于旧记录，直接原地覆写
        if new_len <= old_len:
            self._buffer[old_offset : old_offset + new_len] = new_record
            self._buffer[old_offset + new_len : old_offset + old_len] = b"\x00" * (old_len - new_len)
            self._write_slot(slot_id, old_offset, new_len)
            return True

        # 情况 2：即使回收旧记录空间并整理碎片仍然放不下，交由上层迁移到其他页
        if new_len > self.total_free_space() + old_len:
            return False

        # 情况 3：页内放得下，先释放旧记录，必要时整理碎片，再从空闲区末尾分配新位置
        self._buffer[old_offset : old_offset + old_len] = b"\x00" * old_len
        self._write_slot(slot_id, 0, 0)
        if self.contiguous_free_space() < new_len:
            self.compact()

        self.free_space_offset -= new_len
        self._buffer[self.free_space_offset : self.free_space_offset + new_len] = new_record
        self._write_slot(slot_id, self.free_space_offset, new_len)
        self._sync_header()
        return True

    def compact(self) -> None:
        """碎片整理：保持所有 slot_id 不变，把存活记录紧贴页尾重新排列。"""
        live_records = list(self.iter_records())
        slot_array_end = HEADER_SIZE + self.slot_count * SLOT_SIZE
        cursor = PAGE_SIZE
        for slot_id, record in live_records:
            cursor -= len(record)
            self._buffer[cursor : cursor + len(record)] = record
            self._write_slot(slot_id, cursor, len(record))
        self._buffer[slot_array_end:cursor] = b"\x00" * (cursor - slot_array_end)
        self.free_space_offset = cursor
        self._sync_header()

    def iter_records(self) -> Iterator[tuple[int, bytes]]:
        """按槽位顺序产出所有存活记录 (slot_id, record_bytes)。"""
        for slot_id in range(self.slot_count):
            offset, length = self._read_slot(slot_id)
            if length > 0:
                yield slot_id, bytes(self._buffer[offset : offset + length])

    def page_stats(self) -> dict[str, int | float]:
        """返回当前页的空间使用统计。"""
        live_bytes = self._live_data_bytes()
        free_bytes = self.total_free_space()
        contiguous = self.contiguous_free_space()
        used_bytes = PAGE_SIZE - free_bytes
        return {
            "page_id": self.page_id,
            "next_page_id": self._next_page_id,
            "slot_count": self.slot_count,
            "live_count": self.live_count,
            "free_space_offset": self.free_space_offset,
            "used_bytes": used_bytes,
            "free_bytes": free_bytes,
            "contiguous_free_bytes": contiguous,
            "fragment_bytes": free_bytes - contiguous,
            "live_data_bytes": live_bytes,
            "utilization": round(used_bytes / PAGE_SIZE, 4),
        }
