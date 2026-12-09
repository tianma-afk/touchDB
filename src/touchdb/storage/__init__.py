"""本地文件存储模块：4KB 槽页、磁盘管理、LRU 缓冲池、表堆、目录持久化与回滚日志。"""

from .buffer_pool import BufferPoolManager
from .catalog_storage import CatalogStorage, TableEntry
from .disk_manager import DiskManager
from .journal import JOURNAL_FILE_NAME, UndoJournal, restore_from_journal
from .row_codec import decode_row, encode_row
from .slotted_page import SlottedPage
from .table_heap import RID, TableHeap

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
]
