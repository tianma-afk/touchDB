"""分页表堆（Table Heap）与 JSON 行编解码器。

直接管理单张表的 `.tdb` 定长 4KB 页文件：
- 页号连续为 0 .. page_count - 1，每行由 RID(page_id, slot_id) 定位。
- 插入优先写最后一页，放不下时直接在文件末尾追加新页。
- 更新统一采用删旧插新策略；扫描按页号顺序逐页读取。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import json
from pathlib import Path
from typing import BinaryIO

from touchdb.catalog import DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError
from touchdb.storage.slotted_page import MAX_RECORD_SIZE, PAGE_SIZE, SlottedPage


def encode_row(schema: TableSchema, row: Row) -> bytes:
    """校验并将一行元组编码为紧凑 UTF-8 JSON 字节串。"""
    if not isinstance(row, (tuple, list)) or len(row) != len(schema.columns):
        raise DatabaseError(f"表 '{schema.name}' 的行数据期望 {len(schema.columns)} 列")

    normalized: list[Value] = []
    for column, value in zip(schema.columns, row):
        column.validate(value)
        if value is not None and column.data_type is DataType.REAL:
            value = float(value)
        normalized.append(value)

    try:
        return json.dumps(
            normalized, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise DatabaseError(f"编码表 '{schema.name}' 的行数据失败: {error}") from error


def decode_row(schema: TableSchema, payload: bytes) -> Row:
    """将 UTF-8 JSON 字节串解码并校验回行元组。"""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise DatabaseError("行数据载荷必须是字节类型")

    try:
        values = json.loads(bytes(payload).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DatabaseError(f"行数据已损坏: {error}") from error

    if not isinstance(values, list) or len(values) != len(schema.columns):
        raise DatabaseError("行数据已损坏：列数与表结构不匹配")

    result: list[Value] = []
    for column, value in zip(schema.columns, values):
        column.validate(value)
        if value is not None and column.data_type is DataType.REAL:
            value = float(value)
        result.append(value)
    return tuple(result)


@dataclass(frozen=True, order=True)
class RID:
    """记录物理位置（Record ID）：页号 + 页内槽位号。"""

    page_id: int
    slot_id: int


class TableHeap:
    """单张表的 4KB 分页文件堆，直接按页读写 `.tdb` 文件。"""

    def __init__(self, schema: TableSchema, file_path: Path, handle: BinaryIO, page_count: int) -> None:
        self.schema = schema
        self.file_path = file_path
        self._file: BinaryIO | None = handle
        self._page_count = page_count

    @classmethod
    def create(cls, schema: TableSchema, file_path: Path | str) -> TableHeap:
        """新建 `.tdb` 表堆文件并写入初始空白首页。"""
        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("w+b")
        try:
            handle.write(SlottedPage.create(0).to_bytes())
            handle.flush()
            return cls(schema, path, handle, 1)
        except Exception:
            handle.close()
            raise

    @classmethod
    def open(cls, schema: TableSchema, file_path: Path | str) -> TableHeap:
        """打开已有 `.tdb` 表堆文件并校验 4KB 对齐。"""
        path = Path(file_path)
        if not path.exists():
            raise DatabaseError(f"表堆文件不存在: '{path}'")
        if path.is_dir():
            raise DatabaseError(f"表堆路径不能是目录: '{path}'")

        file_size = path.stat().st_size
        if file_size == 0 or file_size % PAGE_SIZE != 0:
            raise DatabaseError(
                f"表堆文件 '{path}' 已损坏：大小 {file_size} 字节无效或未按 {PAGE_SIZE} 字节对齐"
            )
        return cls(schema, path, path.open("r+b"), file_size // PAGE_SIZE)

    @property
    def page_count(self) -> int:
        return self._page_count

    def _require_open(self) -> BinaryIO:
        if self._file is None:
            raise DatabaseError(f"表 '{self.schema.name}' 的表堆已关闭")
        return self._file

    def _read_page(self, page_id: int) -> SlottedPage:
        handle = self._require_open()
        if isinstance(page_id, bool) or not isinstance(page_id, int) or not (0 <= page_id < self._page_count):
            raise DatabaseError(f"页号 {page_id!r} 超出范围 [0, {self._page_count})")
        handle.seek(page_id * PAGE_SIZE)
        page = SlottedPage.from_bytes(handle.read(PAGE_SIZE))
        if page.page_id != page_id:
            raise DatabaseError(f"页头页号不匹配：期望 {page_id}，实际为 {page.page_id}")
        return page

    def _write_page(self, page: SlottedPage) -> None:
        handle = self._require_open()
        handle.seek(page.page_id * PAGE_SIZE)
        handle.write(page.to_bytes())

    def _insert_encoded(self, record: bytes) -> RID:
        if len(record) > MAX_RECORD_SIZE:
            raise DatabaseError(f"记录长度 {len(record)} 字节超出单页上限 {MAX_RECORD_SIZE} 字节")

        last_id = self._page_count - 1
        page = self._read_page(last_id)
        slot_id = page.insert_record(record)
        if slot_id is not None:
            self._write_page(page)
            return RID(last_id, slot_id)

        new_page = SlottedPage.create(self._page_count)
        slot_id = new_page.insert_record(record)
        assert slot_id is not None
        self._write_page(new_page)
        self._page_count += 1
        return RID(new_page.page_id, slot_id)

    def insert_row(self, row: Row) -> RID:
        """编码并插入一行：优先写入尾页，放不下时追加新页。"""
        self._require_open()
        return self._insert_encoded(encode_row(self.schema, row))

    def delete_row(self, rid: RID) -> bool:
        """按 RID 逻辑删除一行；已删除返回 False。"""
        page = self._read_page(rid.page_id)
        if not page.delete_record(rid.slot_id):
            return False
        self._write_page(page)
        return True

    def update_row(self, rid: RID, new_row: Row) -> RID:
        """更新指定 RID 的行：先删旧记录再插入新记录，返回新 RID。"""
        self._require_open()
        new_record = encode_row(self.schema, new_row)
        if len(new_record) > MAX_RECORD_SIZE:
            raise DatabaseError(f"记录长度 {len(new_record)} 字节超出单页上限 {MAX_RECORD_SIZE} 字节")

        page = self._read_page(rid.page_id)
        if not page.delete_record(rid.slot_id):
            raise DatabaseError(f"槽位 {rid.slot_id} 已被删除，无法更新")
        self._write_page(page)
        return self._insert_encoded(new_record)

    def iter_rows_with_rid(self) -> Iterator[tuple[RID, Row]]:
        """按页号顺序流式遍历全表存活记录，产出 (RID, Row)。"""
        self._require_open()
        for page_id in range(self._page_count):
            page = self._read_page(page_id)
            for slot_id, raw in page.iter_records():
                yield RID(page_id, slot_id), decode_row(self.schema, raw)

    def iter_rows(self) -> Iterator[Row]:
        """按页号顺序流式遍历全表存活行。"""
        for _, row in self.iter_rows_with_rid():
            yield row

    def flush(self) -> None:
        """将文件缓冲区刷到操作系统。"""
        self._require_open().flush()

    def close(self) -> None:
        """刷盘并关闭文件句柄。"""
        if self._file is None:
            return
        try:
            if not self._file.closed:
                self._file.flush()
                self._file.close()
        finally:
            self._file = None

    def drop(self) -> None:
        """关闭句柄并删除 `.tdb` 文件（兼容 Windows 文件锁）。"""
        self.close()
        self.file_path.unlink(missing_ok=True)

    def __enter__(self) -> TableHeap:
        self._require_open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
