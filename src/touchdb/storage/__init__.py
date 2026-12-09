"""本地文件存储模块：4KB 槽页、轻量 LRU 页文件、表堆与目录持久化。"""

from .catalog_storage import CatalogStorage, TableEntry
from .page_file import PageFile
from .row_codec import decode_row, encode_row
from .slotted_page import MAX_RECORD_SIZE, PAGE_SIZE, SlottedPage
from .table_heap import RID, TableHeap

__all__ = [
    "CatalogStorage",
    "MAX_RECORD_SIZE",
    "PAGE_SIZE",
    "PageFile",
    "RID",
    "SlottedPage",
    "TableEntry",
    "TableHeap",
    "decode_row",
    "encode_row",
]
