from dataclasses import dataclass

from touchdb.errors import DatabaseError


@dataclass(frozen=True)
class IndexDefinition:
    """索引的元数据定义：在哪张表的哪一列上建索引，以及键是否必须唯一。"""

    name: str
    table_name: str
    column_name: str
    unique: bool = False

    def __post_init__(self) -> None:
        if not self.name:
            raise DatabaseError("Index name cannot be empty")
        if not self.table_name:
            raise DatabaseError("Index table name cannot be empty")
        if not self.column_name:
            raise DatabaseError("Index column name cannot be empty")
