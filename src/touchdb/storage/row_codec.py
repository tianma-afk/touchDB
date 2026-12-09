"""行记录编解码器"""

from __future__ import annotations

import json

from touchdb.catalog import DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError


def encode_row(schema: TableSchema, row: Row) -> bytes:
    """校验并将一行元组编码为紧凑 UTF-8 JSON 字节串。"""
    if not isinstance(row, (tuple, list)) or len(row) != len(schema.columns):
        raise DatabaseError(
            f"表 '{schema.name}' 的行数据期望 {len(schema.columns)} 列"
        )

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
