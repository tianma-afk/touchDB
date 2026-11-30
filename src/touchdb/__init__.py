"""TouchDB: an educational relational database engine."""

from touchdb.database import Database, QueryResult
from touchdb.errors import DatabaseError

__all__ = ["Database", "DatabaseError", "QueryResult"]
