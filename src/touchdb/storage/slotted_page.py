"""4KB 定长槽页（Slotted Page）。

页内布局（共 4096 字节）：
- [0..8)              页头：page_id(uint32), slot_count(uint16), free_space_offset(uint16)
- [8..8+4*n)          槽位数组（向高地址增长）：每项 4 字节 (offset, length)，(0, 0) 表示空槽
- 中间                连续空闲空间
- [free_offset..4096) 记录数据区（从页尾向低地址逆向增长）
"""

from __future__ import annotations

from collections.abc import Iterator
import struct

from touchdb.errors import DatabaseError

PAGE_SIZE = 4096
HEADER_FORMAT = "<IHH"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 8 字节
SLOT_FORMAT = "<HH"
SLOT_SIZE = struct.calcsize(SLOT_FORMAT)  # 4 字节
MAX_RECORD_SIZE = PAGE_SIZE - HEADER_SIZE - SLOT_SIZE  # 4084 字节

_HEADER = struct.Struct(HEADER_FORMAT)
_SLOT = struct.Struct(SLOT_FORMAT)


class SlottedPage:
    """管理单个 4KB 槽页的内存缓冲区及记录插、查、删操作。"""

    def __init__(
        self,
        buffer: bytearray,
        page_id: int,
        slot_count: int,
        free_space_offset: int,
    ) -> None:
        self._buffer = buffer
        self.page_id = page_id
        self.slot_count = slot_count
        self.free_space_offset = free_space_offset

    @classmethod
    def create(cls, page_id: int) -> SlottedPage:
        """创建空白 4KB 槽页并写入初始页头。"""
        if isinstance(page_id, bool) or not isinstance(page_id, int) or not (0 <= page_id <= 0xFFFFFFFF):
            raise DatabaseError(f"无效的页号: {page_id!r}")
        page = cls(bytearray(PAGE_SIZE), page_id, 0, PAGE_SIZE)
        page._sync_header()
        return page

    @classmethod
    def from_bytes(cls, raw_bytes: bytes | bytearray) -> SlottedPage:
        """从 4096 字节原始页数据反序列化，并校验页头与槽位边界。"""
        if not isinstance(raw_bytes, (bytes, bytearray, memoryview)) or len(raw_bytes) != PAGE_SIZE:
            raise DatabaseError(f"槽页数据必须严格为 {PAGE_SIZE} 字节")

        buffer = bytearray(raw_bytes)
        page_id, slot_count, free_offset = _HEADER.unpack_from(buffer, 0)
        slot_array_end = HEADER_SIZE + slot_count * SLOT_SIZE
        if free_offset > PAGE_SIZE or slot_array_end > free_offset:
            raise DatabaseError("槽页页头已损坏")

        for slot_id in range(slot_count):
            offset, length = _SLOT.unpack_from(buffer, HEADER_SIZE + slot_id * SLOT_SIZE)
            if length == 0:
                if offset != 0:
                    raise DatabaseError(f"空槽位 {slot_id} 数据已损坏")
                continue
            if offset < free_offset or offset + length > PAGE_SIZE:
                raise DatabaseError(f"槽位 {slot_id} 偏移越界")

        return cls(buffer, page_id, slot_count, free_offset)

    def to_bytes(self) -> bytes:
        return bytes(self._buffer)

    def _sync_header(self) -> None:
        _HEADER.pack_into(self._buffer, 0, self.page_id, self.slot_count, self.free_space_offset)

    def _read_slot(self, slot_id: int) -> tuple[int, int]:
        return _SLOT.unpack_from(self._buffer, HEADER_SIZE + slot_id * SLOT_SIZE)

    def _write_slot(self, slot_id: int, offset: int, length: int) -> None:
        _SLOT.pack_into(self._buffer, HEADER_SIZE + slot_id * SLOT_SIZE, offset, length)

    def _check_slot_id(self, slot_id: int) -> None:
        if isinstance(slot_id, bool) or not isinstance(slot_id, int) or not (0 <= slot_id < self.slot_count):
            raise DatabaseError(f"槽位号 {slot_id!r} 超出范围 [0, {self.slot_count})")

    def free_space(self) -> int:
        """槽数组末尾到数据区起点之间的剩余空闲字节数。"""
        return self.free_space_offset - (HEADER_SIZE + self.slot_count * SLOT_SIZE)

    def insert_record(self, record: bytes) -> int | None:
        """插入记录并返回 slot_id；优先复用空槽，空间不足返回 None。"""
        if not isinstance(record, (bytes, bytearray, memoryview)):
            raise DatabaseError("记录内容必须是字节类型")
        record_len = len(record)
        if record_len == 0 or record_len > MAX_RECORD_SIZE:
            raise DatabaseError(f"无效的记录长度 {record_len}（必须在 1..{MAX_RECORD_SIZE} 字节之间）")

        empty_slot = next((i for i in range(self.slot_count) if self._read_slot(i)[1] == 0), None)
        required = record_len if empty_slot is not None else record_len + SLOT_SIZE
        if self.free_space() < required:
            return None

        self.free_space_offset -= record_len
        self._buffer[self.free_space_offset : self.free_space_offset + record_len] = record
        if empty_slot is not None:
            slot_id = empty_slot
        else:
            slot_id = self.slot_count
            self.slot_count += 1

        self._write_slot(slot_id, self.free_space_offset, record_len)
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
        return True

    def iter_records(self) -> Iterator[tuple[int, bytes]]:
        """按槽位顺序产出所有存活记录 (slot_id, record_bytes)。"""
        for slot_id in range(self.slot_count):
            offset, length = self._read_slot(slot_id)
            if length > 0:
                yield slot_id, bytes(self._buffer[offset : offset + length])
