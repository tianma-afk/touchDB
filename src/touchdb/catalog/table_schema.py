from dataclasses import dataclass
from .column import Column
from touchdb.errors import DatabaseError
from .data_type import DataType, Value

@dataclass(frozen=True)
class TableSchema:
    name: str
    columns: tuple[Column, ...]

    def __post_init__(self) -> None:
        if not self.name:
            raise DatabaseError("表名不能为空")
        
        if not self.columns:
            raise DatabaseError(f"表 '{self.name}' 至少需要包含一列")
        
        column_names = [column.name.lower() for column in self.columns]
        if len(column_names) != len(set(column_names)):
            raise DatabaseError(f"表 '{self.name}' 中存在重复的列名")
        # 如果数据特征是大概率重复且重复靠前，可以使用下面的算法
        # def has_duplicate(lst):
        #   seen = set()
        #   for x in lst:
        #       if x in seen:
        #         return True
        #     seen.add(x)
        #   return False
    
    def column_index(self, name: str) -> int:
        target = name.lower()
        for index, column in enumerate(self.columns):
            if column.name.lower() == target:
                return index
        raise DatabaseError(f"表 '{self.name}' 中不存在列 '{name}'")

    def resolve_column(self, table_name: str | None, column_name: str) -> int:
        """将列名对应到列下标，写了表名时必须与本表同名（不区分大小写）。"""
        if table_name and table_name.lower() != self.name.lower():
            raise DatabaseError(f"未知表名 '{table_name}'")
        return self.column_index(column_name)

if __name__ == "__main__":
    # 使用示例
    columns = (
        Column(name="id", data_type=DataType.INTEGER, nullable=False),
        Column(name="name", data_type=DataType.TEXT),
        Column(name="age", data_type=DataType.INTEGER),
    )
    schema = TableSchema(name="users", columns=columns)
    print(schema.column_index("name"))  # 输出: 1
