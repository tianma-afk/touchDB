"""TouchDB：轻量级教学关系型数据库引擎。"""

from touchdb.database import Database, QueryResult
from touchdb.errors import DatabaseError

__all__ = ["Database", "DatabaseError", "QueryResult"]
