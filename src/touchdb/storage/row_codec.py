"""行记录二进制编解码器（小端序）。

每条记录的字节格式：
1. 空值位图（Null Bitmap）：占 ceil(列数 / 8) 字节，第 i 列为 None 时第 i 位置 1。
2. 非空字段依次拼接：
   - INTEGER: 8 字节有符号整数（<q）
   - REAL:    8 字节双精度浮点（<d）
   - BOOLEAN: 1 字节布尔值（<?）
   - TEXT:    4 字节长度前缀（<I）+ UTF-8 字节
"""

from __future__ import annotations

import math
import struct

from touchdb.catalog import Column, DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError

_INT64 = struct.Struct("<q")
_FLOAT64 = struct.Struct("<d")
_BOOL = struct.Struct("<?")
_UINT32 = struct.Struct("<I")


def _encode_field(column: Column, value: Value) -> bytes:
    """将单个非空字段编码为小端序字节串（调用前已通过 column.validate）。"""
    if column.data_type is DataType.INTEGER:
        try:
            return _INT64.pack(value)
        except struct.error as error:
            raise DatabaseError(
                f"INTEGER value {value} out of 64-bit range for '{column.name}'"
            ) from error
    if column.data_type is DataType.REAL:
        try:
            return _FLOAT64.pack(float(value))
        except (OverflowError, struct.error, TypeError, ValueError) as error:
            raise DatabaseError(
                f"Invalid REAL value {value!r} for '{column.name}'"
            ) from error
    if column.data_type is DataType.BOOLEAN:
        return _BOOL.pack(value)
    if column.data_type is DataType.TEXT:
        raw = value.encode("utf-8")
        return _UINT32.pack(len(raw)) + raw
    raise DatabaseError(f"Unsupported data type: {column.data_type}")


def _unpack(fmt: struct.Struct, payload: bytes, offset: int, label: str) -> tuple[Value, int]:
    """从 payload[offset:] 解包定长字段，长度不足时报错。"""
    end = offset + fmt.size
    if end > len(payload):
        raise DatabaseError(f"Corrupted row payload: truncated {label}")
    return fmt.unpack_from(payload, offset)[0], end


def _decode_field(column: Column, payload: bytes, offset: int) -> tuple[Value, int]:
    """从 payload[offset:] 解码单个非空字段，返回 (值, 下一个偏移)。"""
    if column.data_type is DataType.INTEGER:
        return _unpack(_INT64, payload, offset, f"INTEGER '{column.name}'")
    if column.data_type is DataType.REAL:
        return _unpack(_FLOAT64, payload, offset, f"REAL '{column.name}'")
    if column.data_type is DataType.BOOLEAN:
        if offset >= len(payload) or payload[offset] not in (0, 1):
            raise DatabaseError(f"Corrupted row payload: invalid BOOLEAN '{column.name}'")
        return bool(payload[offset]), offset + 1
    if column.data_type is DataType.TEXT:
        text_len, body_start = _unpack(_UINT32, payload, offset, f"TEXT length '{column.name}'")
        body_end = body_start + text_len
        if body_end > len(payload):
            raise DatabaseError(f"Corrupted row payload: truncated TEXT '{column.name}'")
        try:
            return bytes(payload[body_start:body_end]).decode("utf-8"), body_end
        except UnicodeDecodeError as error:
            raise DatabaseError(f"Corrupted row payload: invalid UTF-8 '{column.name}'") from error
    raise DatabaseError(f"Unsupported data type: {column.data_type}")


def encode_row(schema: TableSchema, row: Row) -> bytes:
    """校验并将一行元组编码为紧凑字节串。"""
    if not isinstance(row, (tuple, list)) or len(row) != len(schema.columns):
        raise DatabaseError(
            f"Row for table '{schema.name}' expects {len(schema.columns)} column(s)"
        )

    null_bitmap = bytearray(math.ceil(len(schema.columns) / 8))
    parts: list[bytes] = []
    for i, (column, value) in enumerate(zip(schema.columns, row)):
        column.validate(value)
        if value is None:
            null_bitmap[i // 8] |= 1 << (i % 8)
        else:
            parts.append(_encode_field(column, value))
    return bytes(null_bitmap) + b"".join(parts)


def decode_row(schema: TableSchema, payload: bytes) -> Row:
    """按表结构将二进制字节串解码回行元组。"""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise DatabaseError("Row payload must be bytes-like")

    bitmap_size = math.ceil(len(schema.columns) / 8)
    if len(payload) < bitmap_size:
        raise DatabaseError("Corrupted row payload: truncated null bitmap")

    offset = bitmap_size
    values: list[Value] = []
    for i, column in enumerate(schema.columns):
        if payload[i // 8] & (1 << (i % 8)):
            column.validate(None)
            values.append(None)
        else:
            value, offset = _decode_field(column, payload, offset)
            values.append(value)

    if offset != len(payload):
        raise DatabaseError("Corrupted row payload: unexpected trailing bytes")
    return tuple(values)
