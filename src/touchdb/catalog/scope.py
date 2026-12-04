"""查询范围：记录一条查询里能看到哪些表，并将列名对应到拼接行里的下标。"""

from dataclasses import dataclass

from .column import Column
from .table_schema import TableSchema
from touchdb.errors import DatabaseError


@dataclass(frozen=True)
class ScopeTable:
    """查询里的一张表：查询中使用的名字（别名或表名）、表结构，以及第一列在拼接行里的下标。"""

    alias: str
    schema: TableSchema
    offset: int


@dataclass(frozen=True)
class Scope:
    """列名册：按顺序记录查询里的每张表，多表查询的行是各表的行依次拼接而成。"""

    tables: tuple[ScopeTable, ...]

    @classmethod
    def of_table(cls, schema: TableSchema, alias: str | None = None) -> "Scope":
        """创建只含一张表的 Scope，没写别名时用表名。"""
        return cls(tables=()).with_table(schema, alias)

    @property
    def width(self) -> int:
        """拼接行的总列数，也是下一张表第一列的下标。"""
        return sum(len(table.schema.columns) for table in self.tables)

    def with_table(self, schema: TableSchema, alias: str | None = None) -> "Scope":
        """返回追加了一张表的新 Scope，别名不区分大小写且不能重复。"""
        table_alias = alias or schema.name
        for table in self.tables:
            if table.alias.lower() == table_alias.lower():
                raise DatabaseError(f"Duplicate table alias '{table_alias}'")
        new_table = ScopeTable(alias=table_alias, schema=schema, offset=self.width)
        return Scope(tables=self.tables + (new_table,))

    def resolve_column(self, table_name: str | None, column_name: str) -> int:
        """将列名对应到具体的拼接上下标；如果列名前指定了表名就只在那一张表里找，如果没指定，就在所有表中查找。"""
        matched_indexes: list[int] = []
        for table in self._tables_named_or_all(table_name):
            position = _find_column_position(table.schema, column_name)
            if position is not None:
                matched_indexes.append(table.offset + position)

        if not matched_indexes:
            full_name = f"{table_name}.{column_name}" if table_name else column_name
            raise DatabaseError(f"Unknown column '{full_name}'")
        if len(matched_indexes) > 1:
            raise DatabaseError(f"Ambiguous column name '{column_name}'")
        return matched_indexes[0]

    def expand_star(
        self, table_name: str | None = None
    ) -> list[tuple[ScopeTable, Column]]:
        """展开 * 或 表名.*：按拼接行的顺序列出 (表, 列)，没给表名时包含所有表。"""
        ret = []
        for table in self._tables_named_or_all(table_name):
            for column in table.schema.columns:
                ret.append((table, column))
        return ret

    def column_at(self, index: int) -> Column:
        """取出拼接行里第 index 列对应的列定义。"""
        return self.expand_star()[index][1]

    def _tables_named_or_all(self, table_name: str | None) -> tuple[ScopeTable, ...]:
        """给了名字（别名或表名，不区分大小写）就只取那一张表，没给名字就取所有表。"""
        if not table_name:
            return self.tables
        for table in self.tables:
            if table.alias.lower() == table_name.lower():
                return (table,)
        raise DatabaseError(f"Unknown table '{table_name}'")


def _find_column_position(schema: TableSchema, column_name: str) -> int | None:
    """在表结构里按名字（不区分大小写）找列，没有这一列时返回 None。"""
    target_name = column_name.lower()
    for position, column in enumerate(schema.columns):
        if column.name.lower() == target_name:
            return position
    return None
