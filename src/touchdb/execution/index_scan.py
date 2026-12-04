"""索引扫描算子：先在 B+ 树里按键范围找到行位置，再回表读取整行。"""

from collections.abc import Iterator
from dataclasses import dataclass

from touchdb.catalog import Row, Value
from touchdb.index import BPlusTree
from touchdb.storage import TableHeap


@dataclass
class IndexScan:
    """索引范围扫描算子，按键升序输出键落在范围内的整行记录。"""

    heap: TableHeap
    tree: BPlusTree
    # low / high 为 None 表示该侧不设边界；low == high 且两侧都包含就是等值查找。
    # NULL 键本来就不在树里，所以键为 NULL 的行不会被输出。
    low: Value = None
    high: Value = None
    low_inclusive: bool = True
    high_inclusive: bool = True

    def __iter__(self) -> Iterator[Row]:
        # 生成器函数：调用 iter() 时不会执行，第一次取行时才去查树
        entries = self.tree.range_search(
            self.low, self.high, self.low_inclusive, self.high_inclusive
        )
        for _key, rid in entries:
            row = self.heap.get_row(rid)
            # 索引条目指向已被删除的行时直接跳过，结果和全表扫描保持一致
            if row is not None:
                yield row
