"""Local file storage; no external database engine is used."""

from .table_data import TableData 
from .table_storage import TableStorage

__all__ = ["TableData", "TableStorage"]
