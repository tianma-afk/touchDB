"""行转换器类"""

from __future__ import annotations

import json

from touchdb.catalog import DataType, Row, TableSchema, Value
from touchdb.errors import DatabaseError


class RowConverter:
    """行转换器类，用于在表堆中将行数据与字节流进行相互转换。"""

    def __init__(self, schema: TableSchema) -> None:
        self.schema = schema

    def row_to_bytes(self, row: Row) -> bytes:
        if not isinstance(row, (tuple, list)) or len(row) != len(self.schema.columns):
            raise DatabaseError(
                f"表 '{self.schema.name}' 的行数据期望 {len(self.schema.columns)} 列"
            )
        normalized: list[Value] = []
        for column, value in zip(self.schema.columns, row):
            column.validate(value)
            if value is not None and column.data_type is DataType.REAL:
                value = float(value)
            normalized.append(value)
        try:
            return json.dumps(
                normalized, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise DatabaseError(f"编码行数据失败: {error}") from error

    def bytes_to_row(self, data: bytes) -> Row:
        try:
            values = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise DatabaseError(f"行数据已损坏: {error}") from error
        if not isinstance(values, list) or len(values) != len(self.schema.columns):
            raise DatabaseError("行数据已损坏：列数与表结构不匹配")
        result: list[Value] = []
        for column, value in zip(self.schema.columns, values):
            column.validate(value)
            if value is not None and column.data_type is DataType.REAL:
                value = float(value)
            result.append(value)
        return tuple(result)