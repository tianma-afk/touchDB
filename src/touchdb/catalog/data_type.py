from enum import StrEnum

type Value = int | float | str | bool | None
type Row = tuple[Value, ...]

class DataType(StrEnum):
    INTEGER = "INTEGER"
    REAL = "REAL"
    TEXT = "TEXT"
    BOOLEAN = "BOOLEAN"