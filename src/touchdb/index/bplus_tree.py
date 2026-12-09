""" B+ 树索引 """

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
import math
from typing import Any

from touchdb.errors import DatabaseError
from touchdb.storage.table_heap import RID


@dataclass
class BPlusLeafNode:
    """叶节点：存放有序键、每个键对应的 RID 列表，以及前后叶指针。"""

    keys: list[Any] = field(default_factory=list)
    values: list[list[RID]] = field(default_factory=list)
    next_leaf: BPlusLeafNode | None = None
    prev_leaf: BPlusLeafNode | None = None


@dataclass
class BPlusInternalNode:
    """内部路由节点：len(children) == len(keys) + 1。"""

    keys: list[Any] = field(default_factory=list)
    children: list[BPlusLeafNode | BPlusInternalNode] = field(default_factory=list)


def _key_kind(key: Any) -> str:
    """识别键的类型，防止 Python 中 bool 与 int/float 混比（True == 1）。"""
    if isinstance(key, bool):
        return "bool"
    if isinstance(key, (int, float)):
        # 排除 float("nan")，因为它不等于自身，无法在 B+ 树中正确定位
        if isinstance(key, float) and math.isnan(key):
            raise DatabaseError("B+ tree key cannot be NaN")
        return "number"
    if isinstance(key, str):
        return "str"
    raise DatabaseError(f"Unsupported B+ tree key type: '{type(key).__name__}'")


class BPlusTree:
    """支持节点分裂、唯一约束、等值查找、叶链表范围扫描与惰性删除的 B+ 树。"""

    def __init__(self, order: int = 32, unique: bool = False) -> None:
        if isinstance(order, bool) or not isinstance(order, int) or order < 3:
            raise DatabaseError(f"order must be an integer >= 3, got {order!r}")

        self.order = order
        self.unique = unique
        self._max_keys = order - 1
        self.clear()

    # 获取有多少条记录
    @property
    def size(self) -> int:
        return self._entry_count

    def __len__(self) -> int:
        return self._entry_count

    def clear(self) -> None:
        """清空整棵树并重置为高度 1 的空叶根节点。"""
        empty_root = BPlusLeafNode()
        self.root: BPlusLeafNode | BPlusInternalNode = empty_root
        self.head_leaf: BPlusLeafNode = empty_root
        self.height = 1
        self._entry_count = 0
        self._distinct_keys = 0
        self._expected_kind: str | None = None

    def _validate_key(self, key: Any) -> str:
        kind = _key_kind(key)
        if self._expected_kind is not None and kind != self._expected_kind:
            raise DatabaseError(
                f"Incompatible key type '{type(key).__name__}' for B+ tree expecting '{self._expected_kind}'"
            )
        return kind

    def _find_leaf(
        self, key: Any
    ) -> tuple[BPlusLeafNode, list[tuple[BPlusInternalNode, int]]]:
        """从根向下定位 key 所属叶节点，同时返回沿途的 (父节点, 分支下标) 路径。"""
        path: list[tuple[BPlusInternalNode, int]] = []
        node = self.root
        while isinstance(node, BPlusInternalNode):
            idx = bisect_right(node.keys, key)
            path.append((node, idx))
            node = node.children[idx]
        return node, path

    def insert(self, key: Any, rid: RID) -> None:
        """插入 (key, rid)；SQL NULL 键直接忽略，节点满时自动分裂并向上传播。"""
        if not isinstance(rid, RID):
            raise DatabaseError(f"Expected RID, got {type(rid).__name__}")
        if key is None:
            return

        kind = self._validate_key(key)
        leaf, path = self._find_leaf(key)
        pos = bisect_left(leaf.keys, key)

        # 键已存在：检查唯一约束后把 RID 有序插入对应桶（重复 RID 幂等忽略）
        if pos < len(leaf.keys) and leaf.keys[pos] == key:
            bucket = leaf.values[pos]
            if self.unique and bucket:
                raise DatabaseError(f"Duplicate key {key!r} violates unique index")
            rid_pos = bisect_left(bucket, rid)
            if rid_pos < len(bucket) and bucket[rid_pos] == rid:
                return
            bucket.insert(rid_pos, rid)
            self._entry_count += 1
            return

        # 新键插入叶节点
        self._expected_kind = self._expected_kind or kind
        leaf.keys.insert(pos, key)
        leaf.values.insert(pos, [rid])
        self._entry_count += 1
        self._distinct_keys += 1

        if len(leaf.keys) <= self._max_keys:
            return

        # 叶节点满：对半分裂，维护叶节点双向链表，把右叶首键上推给父节点
        mid = len(leaf.keys) // 2
        right_leaf = BPlusLeafNode(
            keys=leaf.keys[mid:],
            values=leaf.values[mid:],
            next_leaf=leaf.next_leaf,
            prev_leaf=leaf,
        )
        if leaf.next_leaf is not None:
            leaf.next_leaf.prev_leaf = right_leaf
        leaf.next_leaf = right_leaf
        leaf.keys = leaf.keys[:mid]
        leaf.values = leaf.values[:mid]

        self._insert_into_parents(path, right_leaf.keys[0], right_leaf)

    def _insert_into_parents(
        self,
        path: list[tuple[BPlusInternalNode, int]],
        promote_key: Any,
        right_child: BPlusLeafNode | BPlusInternalNode,
    ) -> None:
        """把分裂产生的上推键和右子节点沿路径向上插入；根分裂时树高加 1。"""
        while path:
            parent, idx = path.pop()
            parent.keys.insert(idx, promote_key)
            parent.children.insert(idx + 1, right_child)
            if len(parent.keys) <= self._max_keys:
                return

            # 内部节点分裂：中位键继续上推（不留在左右内部子节点中）
            mid = len(parent.keys) // 2
            up_key = parent.keys[mid]
            right_node = BPlusInternalNode(
                keys=parent.keys[mid + 1 :],
                children=parent.children[mid + 1 :],
            )
            parent.keys = parent.keys[:mid]
            parent.children = parent.children[: mid + 1]
            promote_key, right_child = up_key, right_node

        self.root = BPlusInternalNode(keys=[promote_key], children=[self.root, right_child])
        self.height += 1

    def search(self, key: Any) -> list[RID]:
        """等值查询：返回 key 对应的全部 RID 列表拷贝，未命中返回空列表。"""
        if key is None:
            return []
        self._validate_key(key)
        if self._entry_count == 0:
            return []

        leaf, _ = self._find_leaf(key)
        pos = bisect_left(leaf.keys, key)
        if pos < len(leaf.keys) and leaf.keys[pos] == key:
            return list(leaf.values[pos])
        return []

    def range_search(
        self,
        low: Any = None,
        high: Any = None,
        include_low: bool = True,
        include_high: bool = True,
    ) -> list[tuple[Any, RID]]:
        """区间扫描：沿叶链表顺序返回落在边界内的所有 (key, RID)；None 表示该侧无界。"""
        low_kind = self._validate_key(low) if low is not None else None
        high_kind = self._validate_key(high) if high is not None else None
        if low_kind and high_kind and low_kind != high_kind:
            raise DatabaseError(f"Incompatible range bounds: {type(low).__name__} and {type(high).__name__}")
        if self._entry_count == 0:
            return []
        if low is not None and high is not None:
            if low > high or (low == high and not (include_low and include_high)):
                return []

        if low is None:
            leaf: BPlusLeafNode | None = self.head_leaf
            idx = 0
        else:
            leaf, _ = self._find_leaf(low)
            idx = bisect_left(leaf.keys, low) if include_low else bisect_right(leaf.keys, low)

        results: list[tuple[Any, RID]] = []
        while leaf is not None:
            while idx < len(leaf.keys):
                cur_key = leaf.keys[idx]
                if high is not None and (cur_key > high if include_high else cur_key >= high):
                    return results
                for rid in leaf.values[idx]:
                    results.append((cur_key, rid))
                idx += 1
            leaf = leaf.next_leaf
            idx = 0
        return results

    def delete(self, key: Any, rid: RID | None = None) -> bool:
        """惰性删除指定 key（rid 为 None）或特定 (key, rid)；树删空时自动重置。"""
        if rid is not None and not isinstance(rid, RID):
            raise DatabaseError(f"Expected RID, got {type(rid).__name__}")
        if key is None:
            return False
        self._validate_key(key)
        if self._entry_count == 0:
            return False

        leaf, _ = self._find_leaf(key)
        pos = bisect_left(leaf.keys, key)
        if pos >= len(leaf.keys) or leaf.keys[pos] != key:
            return False

        bucket = leaf.values[pos]
        if rid is None:
            self._entry_count -= len(bucket)
            leaf.keys.pop(pos)
            leaf.values.pop(pos)
            self._distinct_keys -= 1
        else:
            rid_pos = bisect_left(bucket, rid)
            if rid_pos >= len(bucket) or bucket[rid_pos] != rid:
                return False
            bucket.pop(rid_pos)
            self._entry_count -= 1
            if not bucket:
                leaf.keys.pop(pos)
                leaf.values.pop(pos)
                self._distinct_keys -= 1

        if self._entry_count == 0:
            self.clear()
        return True

    def iter_all(self) -> Iterator[tuple[Any, RID]]:
        """沿叶链表顺序输出全部 (key, RID)。"""
        leaf: BPlusLeafNode | None = self.head_leaf
        while leaf is not None:
            for key, bucket in zip(leaf.keys, leaf.values):
                for rid in bucket:
                    yield key, rid
            leaf = leaf.next_leaf

    def _count_nodes(self) -> tuple[int, int]:
        leaves, internals = 0, 0
        stack: list[BPlusLeafNode | BPlusInternalNode] = [self.root]
        while stack:
            node = stack.pop()
            if isinstance(node, BPlusLeafNode):
                leaves += 1
            else:
                internals += 1
                stack.extend(node.children)
        return leaves, internals

    def node_count(self) -> int:
        leaves, internals = self._count_nodes()
        return leaves + internals

    def stats(self) -> dict[str, int | bool]:
        leaves, internals = self._count_nodes()
        return {
            "order": self.order,
            "unique": self.unique,
            "height": self.height,
            "entry_count": self._entry_count,
            "distinct_keys": self._distinct_keys,
            "leaf_count": leaves,
            "internal_count": internals,
        }
