from dataclasses import dataclass, field
from touchdb.catalog import TableSchema, Row



@dataclass
class TableData:
    """表在内存中的数据表示"""
    schema: TableSchema
    rows: list[Row] = field(default_factory=list)


