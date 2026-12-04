from dataclasses import dataclass
from .data_type import DataType, Value, Row

from touchdb.errors import DatabaseError
from typing import ClassVar

@dataclass(frozen=True)
class Column:
    name: str
    data_type: DataType
    nullable: bool = True

    #共享类变量
    _ALLOWED_TYPES: ClassVar[dict[DataType, tuple[type, ...]]] = {
        DataType.INTEGER: (int,),
        DataType.REAL: (int, float),
        DataType.TEXT: (str,),
        DataType.BOOLEAN: (bool,),
    }

    # dataclass 会自动生成 __init__，但我们可以在 __post_init__ 中添加验证逻辑，在对象创建后执行。
    def __post_init__(self) -> None:
        if not self.name:
            raise DatabaseError("Column name cannot be empty")

        if not isinstance(self.data_type, DataType):
            try:
                # 使用 object.__setattr__ 方法绕过 frozen dataclass 的限制，把 data_type 属性设置为一个合法的 DataType 枚举成员。
                object.__setattr__(self, "data_type", DataType(self.data_type))
            except ValueError as error:
                raise DatabaseError(f"Unsupported data type: {self.data_type}") from error
    
    def validate(self, value: Value) -> None:
        if value is None:
            if not self.nullable:
                raise DatabaseError(
                    f"Column '{self.name}' cannot be NULL"
                )
            return

        if type(value) not in self._ALLOWED_TYPES[self.data_type]:
            raise DatabaseError(
                f"Column '{self.name}' expects {self.data_type} but got {type(value).__name__}"
            )