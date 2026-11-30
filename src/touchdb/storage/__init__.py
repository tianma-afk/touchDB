"""Local file storage; no external database engine is used."""

from .buffer_pool import BufferPoolManager
from .catalog_storage import CatalogStorage, TableEntry
from .disk_manager import DiskManager
from .journal import JOURNAL_FILE_NAME, UndoJournal, restore_from_journal
from .row_codec import decode_row, encode_row
from .slotted_page import SlottedPage
from .table_heap import RID, TableHeap

# Day 2~4 过渡期整表 JSON 存储实现（已由 CatalogStorage + TableHeap 替代，保留以供参考）
from .table_data import TableData
from .table_storage import TableStorage

__all__ = [
    "BufferPoolManager",
    "CatalogStorage",
    "DiskManager",
    "JOURNAL_FILE_NAME",
    "RID",
    "SlottedPage",
    "TableEntry",
    "TableHeap",
    "UndoJournal",
    "decode_row",
    "encode_row",
    "restore_from_journal",
    "TableData",
    "TableStorage",
]
