"""表堆的定义"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from touchdb.catalog import Row, TableSchema
from touchdb.errors import DatabaseError
from touchdb.storage.page import HEADER_SIZE, PAGE_SIZE, SLOT_SIZE, Page
from touchdb.storage.row_converter import RowConverter

MAX_RECORD_SIZE = PAGE_SIZE - HEADER_SIZE - SLOT_SIZE


@dataclass(frozen=True, order=True)
class RecordID:
    """行ID类，用于唯一标识表堆中的一行数据。"""

    page_id: int
    slot_id: int


class TableHeap:
    """表堆：管理表的页面集合，提供插入、删除、更新和查询等操作。"""

    def __init__(self, schema: TableSchema, file_path: Path, handle: BinaryIO, page_count: int) -> None:
        self.schema = schema
        self.file_path = file_path
        self.file = handle
        self._page_count = page_count
        self.pages: list[Page] = []  # 页面列表
        self.converter = RowConverter(schema)  # 行与字节流转换器

    @classmethod
    def create(cls, schema: TableSchema, file_path: Path | str) -> TableHeap:
        """创建一个新的表堆"""
        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)  # 确保目录存在
        handle = path.open("w+b")  # 以二进制读写模式打开文件
        try:
            # 初始化表堆，写入页数为1
            handle.write(Page.create(0).to_bytes())  # 写入第一页
            handle.flush()
            return cls(schema, path, handle, 1)
        except Exception:
            handle.close()
            raise

    @classmethod
    def load_from_file(cls, schema: TableSchema, file_path: Path | str) -> TableHeap:
        """加载一个已有的表堆"""
        path = Path(file_path)
        if not path.exists():
            raise DatabaseError(f"表堆文件 '{path}' 不存在")
        if path.is_dir():
            raise DatabaseError(f"表堆路径不能是目录: '{path}'")
        handle = path.open("r+b")  # 以二进制读写模式打开文件
        try:
            handle.seek(0, 2)  # 移动到文件末尾
            file_size = handle.tell()
            if file_size == 0 or file_size % PAGE_SIZE != 0:
                raise DatabaseError(f"表堆文件 '{path}' 已损坏：大小未按 {PAGE_SIZE} 字节对齐")
            page_count = file_size // PAGE_SIZE
            return cls(schema, path, handle, page_count)
        except Exception:
            handle.close()
            raise

    @property
    def page_count(self) -> int:
        """返回表堆的页面数量"""
        return self._page_count

    def require_load(self) -> BinaryIO:
        """确保表堆的页面已加载到内存中"""
        if self.file.closed:
            raise DatabaseError(f"表 '{self.schema.name}' 的表堆文件已关闭")
        if not self.pages:
            self.file.seek(0)
            for _ in range(self._page_count):
                self.pages.append(Page.from_bytes(self.file.read(PAGE_SIZE)))
        return self.file

    def check_page_id(self, page_id: int) -> None:
        """检查页号是否有效"""
        if page_id < 0 or page_id >= self._page_count:
            raise DatabaseError(f"页号 {page_id} 超出范围")

    def read_page(self, page_id: int) -> Page:
        """读取指定页号的页面"""
        self.check_page_id(page_id)
        self.require_load()
        return self.pages[page_id]

    def write_page(self, page: Page) -> None:
        """将页面写回文件"""
        handle = self.require_load()
        self.check_page_id(page.page_id)
        handle.seek(page.page_id * PAGE_SIZE)
        handle.write(page.to_bytes())
        handle.flush()

    def _insert_bytes(self, row_data: bytes) -> RecordID:
        """将已编码的字节记录写入页面，并立即写回磁盘，返回行ID"""
        if len(row_data) == 0 or len(row_data) > MAX_RECORD_SIZE:
            raise DatabaseError(f"记录长度 {len(row_data)} 无效（必须在 1..{MAX_RECORD_SIZE} 字节之间）")

        self.require_load()
        # 查找有足够空间的页面（需预留记录本体 + 4字节槽位）
        for page in self.pages:
            if page.free_space() >= len(row_data) + SLOT_SIZE:
                slot_id = page.insert_record(row_data)
                self.write_page(page)
                return RecordID(page.page_id, slot_id)

        # 如果没有足够空间的页面，则创建新页面
        new_page = Page.create(len(self.pages))
        slot_id = new_page.insert_record(row_data)
        self.pages.append(new_page)
        self._page_count += 1
        self.write_page(new_page)
        return RecordID(new_page.page_id, slot_id)

    def insert_row(self, row: Row) -> RecordID:
        """编码并插入一行数据，返回行ID"""
        self.require_load()
        encoded = self.converter.row_to_bytes(row)
        return self._insert_bytes(encoded)

    def delete_row(self, rid: RecordID) -> bool:
        """逻辑删除指定行ID的行，成功删除返回 True，若已删除返回 False"""
        page = self.read_page(rid.page_id)
        _, record_length = page.read_slot(rid.slot_id)
        if record_length == 0:
            return False
        page.delete_record(rid.slot_id)
        self.write_page(page)  # 写回页面
        return True

    def update_row(self, rid: RecordID, new_row: Row) -> RecordID:
        """更新指定行ID的行数据：放得下则原地更新，放不下则删旧插新并返回新行ID"""
        self.require_load()
        new_row_data = self.converter.row_to_bytes(new_row)
        if len(new_row_data) == 0 or len(new_row_data) > MAX_RECORD_SIZE:
            raise DatabaseError(f"记录长度 {len(new_row_data)} 无效（必须在 1..{MAX_RECORD_SIZE} 字节之间）")

        page = self.read_page(rid.page_id)
        record_offset, record_length = page.read_slot(rid.slot_id)
        if record_length == 0:
            raise DatabaseError(f"槽位 {rid.slot_id} 已被删除，无法更新")

        if len(new_row_data) <= record_length:
            # 原地覆写，清零多余旧字节，并同步更新槽位长度
            page.buffer[record_offset : record_offset + len(new_row_data)] = new_row_data
            page.buffer[record_offset + len(new_row_data) : record_offset + record_length] = (
                b"\x00" * (record_length - len(new_row_data))
            )
            page.write_slot(rid.slot_id, record_offset, len(new_row_data))
            self.write_page(page)
            return rid

        if page.free_space() >= len(new_row_data):
            # 本页空闲空间足够：清零旧数据区并在本页新位置写入，复用原槽位以保持行顺序
            page.buffer[record_offset : record_offset + record_length] = b"\x00" * record_length
            page.free_space_offset -= len(new_row_data)
            page.buffer[page.free_space_offset : page.free_space_offset + len(new_row_data)] = new_row_data
            page.write_slot(rid.slot_id, page.free_space_offset, len(new_row_data))
            page.buffer[6:8] = page.free_space_offset.to_bytes(2, byteorder="little")
            self.write_page(page)
            return rid

        # 本页放不下：删旧插新并返回新的行ID
        page.delete_record(rid.slot_id)
        self.write_page(page)
        return self._insert_bytes(new_row_data)

    def iter_rows_with_rid(self) -> Iterator[tuple[RecordID, Row]]:
        """按页号与槽位顺序遍历所有存活记录，产出 (RecordID, Row)"""
        self.require_load()
        for page in self.pages:
            for slot_id in range(page.slot_count):
                _, record_length = page.read_slot(slot_id)
                if record_length > 0:
                    raw = page.get_record(slot_id)
                    yield RecordID(page.page_id, slot_id), self.converter.bytes_to_row(raw)

    def iter_rows(self) -> Iterator[Row]:
        """按页号与槽位顺序遍历所有存活行"""
        for _, row in self.iter_rows_with_rid():
            yield row

    def save_to_file(self) -> None:
        """将表堆的所有页面写回文件"""
        handle = self.require_load()
        handle.seek(0)
        for page in self.pages:
            handle.write(page.to_bytes())
        handle.flush()

    def flush(self) -> None:
        """将当前修改刷回磁盘文件"""
        self.save_to_file()

    def close(self) -> None:
        """关闭表堆文件"""
        if self.file.closed:
            return
        self.save_to_file()
        self.file.close()

    def delete_file(self) -> None:
        """删除表堆文件"""
        self.close()
        self.file_path.unlink(missing_ok=True)  # 删除文件

    def drop(self) -> None:
        """关闭并删除表堆文件"""
        self.delete_file()

    def __enter__(self) -> TableHeap:
        self.require_load()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
