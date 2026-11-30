"""行记录二进制编解码器（Row Binary Codec）。

每条行记录统一采用小端序（`<`）编码为紧凑字节串：
1. 空值位图（Null Bitmap）：占用 ceil(列数 / 8) 字节。
   第 i 列为 None 时，将 bitmap[i // 8] 的第 (i % 8) 位置 1。
2. 非空字段区：按 schema.columns 顺序依次写入各非空列的值：
   - INTEGER: 8 字节有符号 64 位整数（`<q`）
   - REAL:    8 字节 IEEE 754 双精度浮点数（`<d`）
   - BOOLEAN: 1 字节布尔值（`<?`）
   - TEXT:    4 字节 UTF-8 字节长度前缀（`<I`） + UTF-8 字节内容
"""

from __future__ import annotations

import math
import struct

from touchdb.catalog import Column, DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

_INT64_STRUCT = struct.Struct("<q")
_FLOAT64_STRUCT = struct.Struct("<d")
_BOOL_STRUCT = struct.Struct("<?")
_TEXT_LEN_STRUCT = struct.Struct("<I")


def _encode_field(column: Column, value: Value) -> bytes:
    """将单个非空字段值按列类型编码为小端序字节串。"""
    if column.data_type is DataType.INTEGER:
        if isinstance(value, bool) or not isinstance(value, int):
            raise DatabaseError(
                f"Column '{column.name}' expects INTEGER but got {type(value).__name__}"
            )
        if not (_INT64_MIN <= value <= _INT64_MAX):
            raise DatabaseError(
                f"INTEGER value {value} out of 64-bit signed range for column '{column.name}'"
            )
        return _INT64_STRUCT.pack(value)

    if column.data_type is DataType.REAL:
        try:
            return _FLOAT64_STRUCT.pack(float(value))
        except (OverflowError, struct.error, TypeError, ValueError) as error:
            raise DatabaseError(
                f"Invalid REAL value {value!r} for column '{column.name}'"
            ) from error

    if column.data_type is DataType.BOOLEAN:
        if not isinstance(value, bool):
            raise DatabaseError(
                f"Column '{column.name}' expects BOOLEAN but got {type(value).__name__}"
            )
        return _BOOL_STRUCT.pack(value)

    if column.data_type is DataType.TEXT:
        if not isinstance(value, str):
            raise DatabaseError(
                f"Column '{column.name}' expects TEXT but got {type(value).__name__}"
            )
        text_bytes = value.encode("utf-8")
        if len(text_bytes) > 0xFFFFFFFF:
            raise DatabaseError(
                f"TEXT value too large ({len(text_bytes)} bytes) for column '{column.name}'"
            )
        return _TEXT_LEN_STRUCT.pack(len(text_bytes)) + text_bytes

    raise DatabaseError(f"Unsupported data type: {column.data_type}")


def _decode_field(
    column: Column, payload: bytes | bytearray | memoryview, offset: int
) -> tuple[Value, int]:
    """从 payload[offset:] 解码单个非空字段，返回 (字段值, 新偏移)。"""
    total_len = len(payload)

    if column.data_type is DataType.INTEGER:
        end = offset + _INT64_STRUCT.size
        if end > total_len:
            raise DatabaseError(
                f"Corrupted row payload: truncated INTEGER for column '{column.name}'"
            )
        return _INT64_STRUCT.unpack_from(payload, offset)[0], end

    if column.data_type is DataType.REAL:
        end = offset + _FLOAT64_STRUCT.size
        if end > total_len:
            raise DatabaseError(
                f"Corrupted row payload: truncated REAL for column '{column.name}'"
            )
        return _FLOAT64_STRUCT.unpack_from(payload, offset)[0], end

    if column.data_type is DataType.BOOLEAN:
        end = offset + _BOOL_STRUCT.size
        if end > total_len:
            raise DatabaseError(
                f"Corrupted row payload: truncated BOOLEAN for column '{column.name}'"
            )
        raw_flag = payload[offset]
        if raw_flag not in (0, 1):
            raise DatabaseError(
                f"Corrupted row payload: invalid BOOLEAN byte {raw_flag:#x} for column '{column.name}'"
            )
        return bool(raw_flag), end

    if column.data_type is DataType.TEXT:
        len_end = offset + _TEXT_LEN_STRUCT.size
        if len_end > total_len:
            raise DatabaseError(
                f"Corrupted row payload: truncated TEXT length for column '{column.name}'"
            )
        text_len = _TEXT_LEN_STRUCT.unpack_from(payload, offset)[0]
        if text_len > total_len - len_end:
            raise DatabaseError(
                f"Corrupted row payload: truncated TEXT body for column '{column.name}'"
            )
        text_end = len_end + text_len
        try:
            text_value = bytes(payload[len_end:text_end]).decode("utf-8")
        except UnicodeDecodeError as error:
            raise DatabaseError(
                f"Corrupted row payload: invalid UTF-8 in column '{column.name}'"
            ) from error
        return text_value, text_end

    raise DatabaseError(f"Unsupported data type: {column.data_type}")


def encode_row(schema: TableSchema, row: Row) -> bytes:
    """按表结构校验并将一行数据编码为二进制字节串。"""
    if not isinstance(row, (tuple, list)):
        raise DatabaseError(
            f"Row for table '{schema.name}' must be a tuple or list, got {type(row).__name__}"
        )
    if len(row) != len(schema.columns):
        raise DatabaseError(
            f"Row for table '{schema.name}' expects {len(schema.columns)} column(s), got {len(row)}"
        )

    # 空值位图位于行首：每 8 列占 1 字节，低位对应较小的列下标
    bitmap_size = math.ceil(len(schema.columns) / 8)
    null_bitmap = bytearray(bitmap_size)
    encoded_fields: list[bytes] = []

    for index, (column, value) in enumerate(zip(schema.columns, row)):
        column.validate(value)
        if value is None:
            null_bitmap[index // 8] |= 1 << (index % 8)
            continue
        encoded_fields.append(_encode_field(column, value))

    return bytes(null_bitmap) + b"".join(encoded_fields)


def decode_row(schema: TableSchema, payload: bytes) -> Row:
    """将二进制字节串按表结构解码为行元组，并在截断或越界时抛出 DatabaseError。"""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise DatabaseError("Row payload must be bytes-like")

    bitmap_size = math.ceil(len(schema.columns) / 8)
    if len(payload) < bitmap_size:
        raise DatabaseError(
            f"Corrupted row payload: expected at least {bitmap_size} byte(s) for null bitmap, got {len(payload)}"
        )

    offset = bitmap_size
    values: list[Value] = []

    for index, column in enumerate(schema.columns):
        is_null = bool(payload[index // 8] & (1 << (index % 8)))
        if is_null:
            column.validate(None)
            values.append(None)
            continue
        value, offset = _decode_field(column, payload, offset)
        values.append(value)

    if offset != len(payload):
        raise DatabaseError(
            f"Corrupted row payload: {len(payload) - offset} unexpected trailing byte(s)"
        )

    return tuple(values)
