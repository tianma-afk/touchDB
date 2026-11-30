from pathlib import Path
from touchdb.storage import TableData
from touchdb.catalog import TableSchema, Column, DataType
from touchdb.errors import DatabaseError
import json

class TableStorage:
    """管理表的文件与内存的映射关系"""

    def __init__(self, data_dir: Path | str = "data"):
        self.data_dir = Path(data_dir)
        # 确保数据目录存在
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # 创建一个字典来存储表的映射关系
        self.table_map: dict[str, TableData] = {}
        self.load_all()

    def load_all(self) -> None:
        """加载所有表的数据"""
        for table_file in self.data_dir.glob("*.json"):
            table_name = table_file.stem
            # 从文件加载表数据
            table_data = self.load_table_from_file(table_file)
            self.table_map[table_data.schema.name.lower()] = table_data

    def load_table_from_file(self, table_file: Path) -> TableData:
        """从文件加载表数据"""
        # 从文件中读取表的 schema 和 rows
        schema, rows = self.read_table_file(table_file)
        return TableData(schema=schema, rows=rows)

    def read_table_file(self, table_file: Path) -> tuple:
        """读取表文件，返回 schema 和 rows"""
        with table_file.open("r", encoding="utf-8") as f:
            data = json.load(f)
        # 数据文件包含 'schema' 和 'rows' 两个字段
        schema_data = data["schema"]
        rows_data = data["rows"]
        # 将 schema_data 转换为 TableSchema 对象
        columns = tuple(Column(name=col["name"], data_type=DataType[col["data_type"]], nullable=col["nullable"]) for col in schema_data["columns"])
        schema = TableSchema(name=schema_data["name"], columns=columns)
        rows = [tuple(row) for row in rows_data]
        return schema, rows

    def has_table(self, table_name: str) -> bool:
        """检查表是否存在"""
        return table_name.lower() in self.table_map

    def list_tables(self) -> list[str]:
        """返回已创建表的规范表名列表，按表名稳定排序"""
        return sorted(
            (table_data.schema.name for table_data in self.table_map.values()),
            key=str.lower,
        )
    
    def get_table(self, table_name: str) -> TableData:
        """获取表的数据"""
        if not self.has_table(table_name):
            raise DatabaseError(f"Table '{table_name}' does not exist")
        return self.table_map[table_name.lower()]

    def create_table(self, schema: TableSchema) -> TableData:
        """创建新表"""
        table_name = schema.name.lower()
        if self.has_table(table_name):
            raise DatabaseError(f"Table '{table_name}' already exists")
        # 创建新的 TableData 对象
        table_data = TableData(schema=schema, rows=[])
        self.table_map[table_name] = table_data
        # 将表数据保存到文件
        self.save_table(table_data)
        return table_data

    def drop_table(self, table_name: str, if_exists: bool = False) -> bool:
        """删除指定表（同时移除内存映射与磁盘数据文件），返回是否实际执行了删除"""
        key = table_name.lower()
        table_data = self.table_map.get(key)
        if table_data is None:
            if if_exists:
                return False
            raise DatabaseError(f"Table '{table_name}' does not exist")

        table_file = self.data_dir / f"{table_data.schema.name}.json"
        table_file.unlink(missing_ok=True)
        del self.table_map[key]
        return True
    
    def save_table(self, table_data: TableData) -> None:
        """将表数据保存到文件"""
        table_file = self.data_dir / f"{table_data.schema.name}.json"
        # 将 TableData 对象转换为字典
        data = {
            "schema": {
                "name": table_data.schema.name,
                "columns": [{"name": col.name, "data_type": col.data_type.name, "nullable": col.nullable} for col in table_data.schema.columns]
            },
            "rows": table_data.rows
        }
        # 写入临时文件，重命名替换
        # 目的是避免在写入过程中出现异常导致数据文件损坏
        temp_file = table_file.with_suffix(".tmp")
        with temp_file.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        temp_file.replace(table_file)
