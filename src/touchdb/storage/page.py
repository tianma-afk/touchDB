""" 页面定义 """
from __future__ import annotations

from touchdb.errors import DatabaseError


#定义常量
PAGE_SIZE = 4096  # 页面大小
HEADER_FORMAT = "<IHH"  # 页头格式: 页号(4字节), 槽位数(2字节), 空闲空间偏移(2字节)
HEADER_SIZE = 8  # 页头大小
SLOT_FORMAT = "<HH"  # 槽位格式: 记录偏移(2字节), 记录长度(2字节)
SLOT_SIZE = 4  # 槽位大小


class Page:
    """页面类"""
    def __init__(self, 
                buffer: bytearray,
                page_id: int,
                slot_count: int,
                free_space_offset: int
    ) -> None:
        self.buffer = buffer
        self.page_id = page_id
        self.slot_count = slot_count
        self.free_space_offset = free_space_offset

    @classmethod
    def create(cls,page_id: int) -> Page:
        """创建一个新的空页面"""
        buffer = bytearray(PAGE_SIZE)
        # 初始化页头
        buffer[0:4] = page_id.to_bytes(4, byteorder='little')
        buffer[4:6] = (0).to_bytes(2, byteorder='little')  # 槽位数，暂时设为0
        buffer[6:8] = PAGE_SIZE.to_bytes(2, byteorder='little')  # 空闲空间偏移
        return cls(buffer, page_id, 0, PAGE_SIZE)

    def read_slot(self, slot_id: int) -> tuple[int, int]:
        """读取指定槽位的记录偏移和长度"""
        self.check_slot_id(slot_id)
        offset = HEADER_SIZE + slot_id * SLOT_SIZE
        record_offset = int.from_bytes(self.buffer[offset:offset + 2], byteorder='little')
        record_length = int.from_bytes(self.buffer[offset + 2:offset + 4], byteorder='little')
        return record_offset, record_length

    def write_slot(self, slot_id: int, record_offset: int, record_length: int) -> None:
        """写入指定槽位的记录偏移和长度"""
        self.check_slot_id(slot_id)
        offset = HEADER_SIZE + slot_id * SLOT_SIZE
        self.buffer[offset:offset + 2] = record_offset.to_bytes(2, byteorder='little')
        self.buffer[offset + 2:offset + 4] = record_length.to_bytes(2, byteorder='little')

    def check_slot_id(self, slot_id: int) -> None:
        """检查槽位ID是否有效"""
        if slot_id < 0 or slot_id >= self.slot_count:
            raise DatabaseError("Slot ID 超出范围")

    def free_space(self) -> int:
        """计算页面的剩余可用空间"""
        return self.free_space_offset - (HEADER_SIZE + self.slot_count * SLOT_SIZE)

    def insert_record(self, record: bytes) -> int:
        """在页面中插入记录，返回槽位ID"""
        record_length = len(record)
        if self.free_space() < record_length + SLOT_SIZE:
            raise DatabaseError("页面空间不足，无法插入记录")
        # 写入记录数据（从页尾向低地址生长）
        self.free_space_offset -= record_length
        self.buffer[self.free_space_offset:self.free_space_offset + record_length] = record
        # 更新槽位信息（先增加 slot_count 再写槽位）
        slot_id = self.slot_count
        self.slot_count += 1
        self.write_slot(slot_id, self.free_space_offset, record_length)
        # 更新页头信息
        self.buffer[4:6] = self.slot_count.to_bytes(2, byteorder='little')
        self.buffer[6:8] = self.free_space_offset.to_bytes(2, byteorder='little')
        return slot_id

    def get_record(self, slot_id: int) -> bytes:
        """根据槽位ID获取记录数据"""
        self.check_slot_id(slot_id)
        record_offset, record_length = self.read_slot(slot_id)
        return bytes(self.buffer[record_offset:record_offset + record_length])

    def delete_record(self, slot_id: int) -> None:
        """删除指定槽位的记录"""
        self.check_slot_id(slot_id)
        # 将槽位标记为无效（将长度设为0）
        self.write_slot(slot_id, 0, 0)

    def to_bytes(self) -> bytes:
        """将页面内容转换为字节序列"""
        return bytes(self.buffer)

    @classmethod
    def from_bytes(cls, data: bytes) -> Page:
        """从字节序列创建页面"""
        if len(data) != PAGE_SIZE:
            raise DatabaseError(f"字节序列长度必须为 {PAGE_SIZE} 字节")
        buffer = bytearray(data)
        page_id = int.from_bytes(data[0:4], byteorder='little')
        slot_count = int.from_bytes(data[4:6], byteorder='little')
        free_space_offset = int.from_bytes(data[6:8], byteorder='little')
        return cls(buffer, page_id, slot_count, free_space_offset)
