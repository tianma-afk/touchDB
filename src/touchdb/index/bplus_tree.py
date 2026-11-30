"""自研 B+ 树索引数据结构（B+ Tree Index）。

特点与约定：
- 支持可配置阶数 `order >= 3`（每个节点最多保存 `order - 1` 个键）与 `unique` 唯一索引模式。
- 叶节点通过 `prev_leaf` / `next_leaf` 双向链表串联，每个键对应一个有序 `RID` 列表。
- 内部节点路由约定：`key < keys[idx]` 走 `children[idx]`，`key >= keys[idx]` 走 `children[idx + 1]`，
  对应 `bisect_right(node.keys, key)`，并与叶节点分裂上推 `right.keys[0]` 严格一致。
- 显式跳过 SQL `None`（NULL）键，并拦截 Python `bool` 与 `int`/`float` 的混比误判。
"""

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
    """B+ 树叶节点，存放有序键、对应的 RID 桶列表以及双向叶链表指针。"""

    keys: list[Any] = field(default_factory=list)
    values: list[list[RID]] = field(default_factory=list)
    next_leaf: BPlusLeafNode | None = None
    prev_leaf: BPlusLeafNode | None = None


@dataclass
class BPlusInternalNode:
    """B+ 树内部路由节点，满足 len(children) == len(keys) + 1。"""

    keys: list[Any] = field(default_factory=list)
    children: list[BPlusLeafNode | BPlusInternalNode] = field(default_factory=list)


def _classify_key(key: Any) -> str:
    """识别索引键的类型类别，防止 Python 中 bool 与 int/float 发生隐式相等误判。"""
    if isinstance(key, bool):
        return "bool"
    if isinstance(key, (int, float)):
        if isinstance(key, float) and math.isnan(key):
            raise DatabaseError("B+ tree key cannot be NaN")
        return "number"
    if isinstance(key, str):
        return "str"
    try:
        _ = key < key
    except TypeError as error:
        raise DatabaseError(
            f"B+ tree key of type '{type(key).__name__}' is not orderable"
        ) from error
    return f"type:{type(key).__module__}.{type(key).__qualname__}"


def _validate_rid(rid: Any) -> None:
    """校验记录定位符是否为有效的 RID 实例。"""
    if not isinstance(rid, RID):
        raise DatabaseError(f"Expected RID, got {type(rid).__name__}")


def _serialize_node(node: BPlusLeafNode | BPlusInternalNode) -> dict[str, Any]:
    """将单个 B+ 树节点递归序列化为 JSON 友好的字典结构。"""
    if isinstance(node, BPlusLeafNode):
        return {
            "type": "leaf",
            "keys": list(node.keys),
            "values": [
                [[rid.page_id, rid.slot_id] for rid in bucket]
                for bucket in node.values
            ],
        }
    return {
        "type": "internal",
        "keys": list(node.keys),
        "children": [_serialize_node(child) for child in node.children],
    }


class BPlusTree:
    """支持多级分裂、删除重平衡、等值查询与叶链表范围扫描的 B+ 树索引。"""

    def __init__(self, order: int = 32, unique: bool = False) -> None:
        if isinstance(order, bool) or not isinstance(order, int) or order < 3:
            raise DatabaseError(f"order must be an integer >= 3, got {order!r}")
        if not isinstance(unique, bool):
            raise DatabaseError(f"unique must be a boolean, got {unique!r}")

        self._order = order
        self._unique = unique
        self._max_keys = order - 1
        self._min_leaf_keys = order // 2
        self._min_internal_keys = (order - 1) // 2

        empty_root = BPlusLeafNode()
        self._root: BPlusLeafNode | BPlusInternalNode = empty_root
        self._head_leaf: BPlusLeafNode = empty_root
        self._height = 1
        self._entry_count = 0
        self._distinct_keys = 0
        self._key_kind: str | None = None

    @property
    def order(self) -> int:
        """返回 B+ 树的阶数（每个节点最多容纳 order - 1 个键）。"""
        return self._order

    @property
    def unique(self) -> bool:
        """返回当前 B+ 树是否启用唯一键约束。"""
        return self._unique

    @property
    def height(self) -> int:
        """返回当前 B+ 树的高度（空树或单叶根节点高度为 1）。"""
        return self._height

    @property
    def size(self) -> int:
        """返回当前 B+ 树中的 (key, RID) 记录条目总数。"""
        return self._entry_count

    @property
    def root(self) -> BPlusLeafNode | BPlusInternalNode:
        """返回当前树根节点，便于只读检查树结构。"""
        return self._root

    @property
    def head_leaf(self) -> BPlusLeafNode:
        """返回最左侧叶节点（叶链表的起点）。"""
        return self._head_leaf

    def _validate_key_for_tree(self, key: Any) -> str:
        """校验非空键的类型与当前树中已存键类型是否兼容。"""
        kind = _classify_key(key)
        if self._key_kind is not None and kind != self._key_kind:
            raise DatabaseError(
                f"Incompatible key type '{type(key).__name__}' for B+ tree expecting '{self._key_kind}'"
            )
        return kind

    def _find_leaf(self, key: Any) -> BPlusLeafNode:
        """从根节点向下定位 key 所属的叶节点。"""
        node = self._root
        while isinstance(node, BPlusInternalNode):
            # 内部节点路由约定：key < keys[i] 走 children[i]，key >= keys[i] 走 children[i + 1]
            child_idx = bisect_right(node.keys, key)
            node = node.children[child_idx]
        return node

    def _find_leaf_with_path(
        self, key: Any
    ) -> tuple[BPlusLeafNode, list[tuple[BPlusInternalNode, int]]]:
        """定位 key 所属叶节点，并记录沿途经过的 (父内部节点, 子节点下标) 路径。"""
        path: list[tuple[BPlusInternalNode, int]] = []
        node = self._root
        while isinstance(node, BPlusInternalNode):
            # 与 _find_leaf 一致，始终使用 bisect_right 确定下降分支
            child_idx = bisect_right(node.keys, key)
            path.append((node, child_idx))
            node = node.children[child_idx]
        return node, path

    def insert(self, key: Any, rid: RID) -> None:
        """插入一对 (key, rid)；若 key 为 None 则按 SQL NULL 约定忽略。"""
        _validate_rid(rid)
        if key is None:
            return

        key_kind = self._validate_key_for_tree(key)
        leaf, path = self._find_leaf_with_path(key)
        pos = bisect_left(leaf.keys, key)

        if pos < len(leaf.keys) and leaf.keys[pos] == key:
            bucket = leaf.values[pos]
            if self._unique and bucket:
                raise DatabaseError(f"Duplicate key {key!r} violates unique index")
            rid_pos = bisect_left(bucket, rid)
            if rid_pos < len(bucket) and bucket[rid_pos] == rid:
                return
            bucket.insert(rid_pos, rid)
            self._entry_count += 1
            return

        if self._key_kind is None:
            self._key_kind = key_kind

        leaf.keys.insert(pos, key)
        leaf.values.insert(pos, [rid])
        self._entry_count += 1
        self._distinct_keys += 1

        if len(leaf.keys) <= self._max_keys:
            return

        # 叶节点分裂：将右半部分切到新叶节点，维护双向叶链表，并将右叶首键上推给父节点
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

        promote_key = right_leaf.keys[0]
        right_child: BPlusLeafNode | BPlusInternalNode = right_leaf
        self._insert_into_parents(path, promote_key, right_child)

    def _insert_into_parents(
        self,
        path: list[tuple[BPlusInternalNode, int]],
        promote_key: Any,
        right_child: BPlusLeafNode | BPlusInternalNode,
    ) -> None:
        """将分裂产生的新键与右子节点沿祖先路径向上插入，必要时触发内部节点和根节点分裂。"""
        while path:
            parent, child_idx = path.pop()
            parent.keys.insert(child_idx, promote_key)
            parent.children.insert(child_idx + 1, right_child)
            if len(parent.keys) <= self._max_keys:
                return

            # 内部节点分裂：中位键上推，左右两侧切分（上推键不保留在内部子节点中）
            mid = len(parent.keys) // 2
            up_key = parent.keys[mid]
            right_internal = BPlusInternalNode(
                keys=parent.keys[mid + 1 :],
                children=parent.children[mid + 1 :],
            )
            parent.keys = parent.keys[:mid]
            parent.children = parent.children[: mid + 1]
            promote_key = up_key
            right_child = right_internal

        # 分裂传播到原根节点，创建新根内部节点并递增树高
        self._root = BPlusInternalNode(
            keys=[promote_key],
            children=[self._root, right_child],
        )
        self._height += 1

    def search(self, key: Any) -> list[RID]:
        """等值查询指定 key 对应的所有 RID 列表拷贝；key 为 None 或未命中返回空列表。"""
        if key is None:
            return []
        self._validate_key_for_tree(key)
        if self._entry_count == 0:
            return []

        leaf = self._find_leaf(key)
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
        """按开闭区间扫描返回有序的 (key, RID) 列表；low/high 为 None 表示对应侧无界。"""
        low_kind = self._validate_key_for_tree(low) if low is not None else None
        high_kind = self._validate_key_for_tree(high) if high is not None else None
        if low_kind is not None and high_kind is not None and low_kind != high_kind:
            raise DatabaseError(
                f"Incompatible range bounds '{type(low).__name__}' and '{type(high).__name__}'"
            )

        if self._entry_count == 0:
            return []
        if low is not None and high is not None:
            if low > high or (low == high and not (include_low and include_high)):
                return []

        if low is None:
            current: BPlusLeafNode | None = self._head_leaf
            start_idx = 0
        else:
            current = self._find_leaf(low)
            start_idx = (
                bisect_left(current.keys, low)
                if include_low
                else bisect_right(current.keys, low)
            )

        # 沿叶节点 next_leaf 双向链表顺序向后扫描，越过上界后立即终止
        results: list[tuple[Any, RID]] = []
        idx = start_idx
        while current is not None:
            keys = current.keys
            values = current.values
            while idx < len(keys):
                cur_key = keys[idx]
                if high is not None:
                    if cur_key > high if include_high else cur_key >= high:
                        return results
                for rid in values[idx]:
                    results.append((cur_key, rid))
                idx += 1
            current = current.next_leaf
            idx = 0
        return results

    def delete(self, key: Any, rid: RID | None = None) -> bool:
        """删除指定 key（rid 为 None）或桶内特定 (key, rid)；成功删除返回 True。"""
        if rid is not None:
            _validate_rid(rid)
        if key is None:
            return False
        self._validate_key_for_tree(key)
        if self._entry_count == 0:
            return False

        leaf, path = self._find_leaf_with_path(key)
        pos = bisect_left(leaf.keys, key)
        if pos >= len(leaf.keys) or leaf.keys[pos] != key:
            return False

        bucket = leaf.values[pos]
        if rid is None:
            removed_count = len(bucket)
            leaf.keys.pop(pos)
            leaf.values.pop(pos)
            self._entry_count -= removed_count
            self._distinct_keys -= 1
        else:
            rid_pos = bisect_left(bucket, rid)
            if rid_pos >= len(bucket) or bucket[rid_pos] != rid:
                return False
            bucket.pop(rid_pos)
            self._entry_count -= 1
            if bucket:
                return True
            leaf.keys.pop(pos)
            leaf.values.pop(pos)
            self._distinct_keys -= 1

        if self._entry_count == 0:
            self.clear()
            return True

        if leaf is not self._root and len(leaf.keys) < self._min_leaf_keys:
            self._rebalance_after_leaf_delete(leaf, path)
        return True

    def _rebalance_after_leaf_delete(
        self,
        leaf: BPlusLeafNode,
        path: list[tuple[BPlusInternalNode, int]],
    ) -> None:
        """叶节点欠载时向兄弟借键或合并节点，并向上修复内部节点与叶链表指针。"""
        parent, child_idx = path.pop()

        if child_idx > 0:
            left_sib = parent.children[child_idx - 1]
            assert isinstance(left_sib, BPlusLeafNode)
            if len(left_sib.keys) > self._min_leaf_keys:
                leaf.keys.insert(0, left_sib.keys.pop())
                leaf.values.insert(0, left_sib.values.pop())
                parent.keys[child_idx - 1] = leaf.keys[0]
                return

        if child_idx < len(parent.children) - 1:
            right_sib = parent.children[child_idx + 1]
            assert isinstance(right_sib, BPlusLeafNode)
            if len(right_sib.keys) > self._min_leaf_keys:
                leaf.keys.append(right_sib.keys.pop(0))
                leaf.values.append(right_sib.values.pop(0))
                parent.keys[child_idx] = right_sib.keys[0]
                return

        # 无法借键时合并叶节点，并更新双向叶链表跳过被合入的右叶节点
        left_idx = child_idx - 1 if child_idx > 0 else 0
        left_leaf = parent.children[left_idx]
        right_leaf = parent.children[left_idx + 1]
        assert isinstance(left_leaf, BPlusLeafNode)
        assert isinstance(right_leaf, BPlusLeafNode)
        left_leaf.keys.extend(right_leaf.keys)
        left_leaf.values.extend(right_leaf.values)
        left_leaf.next_leaf = right_leaf.next_leaf
        if right_leaf.next_leaf is not None:
            right_leaf.next_leaf.prev_leaf = left_leaf
        right_leaf.prev_leaf = None
        right_leaf.next_leaf = None
        parent.keys.pop(left_idx)
        parent.children.pop(left_idx + 1)

        self._rebalance_internal_upward(parent, path)

    def _rebalance_internal_upward(
        self,
        node: BPlusInternalNode,
        path: list[tuple[BPlusInternalNode, int]],
    ) -> None:
        """沿祖先路径修复内部节点欠载，并在根内部节点键被抽空时降高换根。"""
        while path:
            if len(node.keys) >= self._min_internal_keys:
                return
            grandparent, node_idx = path.pop()

            if node_idx > 0:
                left_sib = grandparent.children[node_idx - 1]
                assert isinstance(left_sib, BPlusInternalNode)
                if len(left_sib.keys) > self._min_internal_keys:
                    node.keys.insert(0, grandparent.keys[node_idx - 1])
                    node.children.insert(0, left_sib.children.pop())
                    grandparent.keys[node_idx - 1] = left_sib.keys.pop()
                    return

            if node_idx < len(grandparent.children) - 1:
                right_sib = grandparent.children[node_idx + 1]
                assert isinstance(right_sib, BPlusInternalNode)
                if len(right_sib.keys) > self._min_internal_keys:
                    node.keys.append(grandparent.keys[node_idx])
                    node.children.append(right_sib.children.pop(0))
                    grandparent.keys[node_idx] = right_sib.keys.pop(0)
                    return

            left_idx = node_idx - 1 if node_idx > 0 else 0
            left_internal = grandparent.children[left_idx]
            right_internal = grandparent.children[left_idx + 1]
            assert isinstance(left_internal, BPlusInternalNode)
            assert isinstance(right_internal, BPlusInternalNode)
            sep_key = grandparent.keys.pop(left_idx)
            grandparent.children.pop(left_idx + 1)
            left_internal.keys.append(sep_key)
            left_internal.keys.extend(right_internal.keys)
            left_internal.children.extend(right_internal.children)

            node = grandparent

        if node is self._root and len(node.keys) == 0:
            self._root = node.children[0]
            self._height -= 1

    def iter_all(self) -> Iterator[tuple[Any, RID]]:
        """沿叶节点双向链表从头到尾顺序产出全部 (key, RID) 条目。"""
        current: BPlusLeafNode | None = self._head_leaf
        while current is not None:
            for key, bucket in zip(current.keys, current.values):
                for rid in bucket:
                    yield (key, rid)
            current = current.next_leaf

    def clear(self) -> None:
        """清空整棵 B+ 树并重置为高度 1 的空叶根节点。"""
        empty_root = BPlusLeafNode()
        self._root = empty_root
        self._head_leaf = empty_root
        self._height = 1
        self._entry_count = 0
        self._distinct_keys = 0
        self._key_kind = None

    def __len__(self) -> int:
        return self._entry_count

    def _count_nodes(self) -> tuple[int, int]:
        """统计当前树中的 (叶节点数, 内部节点数)。"""
        leaf_count = 0
        internal_count = 0
        stack: list[BPlusLeafNode | BPlusInternalNode] = [self._root]
        while stack:
            node = stack.pop()
            if isinstance(node, BPlusLeafNode):
                leaf_count += 1
            else:
                internal_count += 1
                stack.extend(node.children)
        return leaf_count, internal_count

    def node_count(self) -> int:
        """返回树中全部节点（叶节点 + 内部节点）的总数量。"""
        leaf_count, internal_count = self._count_nodes()
        return leaf_count + internal_count

    def stats(self) -> dict[str, int | bool]:
        """汇总当前 B+ 树的阶数、唯一性、高度、记录数与节点数统计信息。"""
        leaf_count, internal_count = self._count_nodes()
        return {
            "order": self._order,
            "unique": self._unique,
            "height": self._height,
            "entry_count": self._entry_count,
            "distinct_keys": self._distinct_keys,
            "leaf_count": leaf_count,
            "internal_count": internal_count,
        }

    def to_dict(self) -> dict[str, Any]:
        """将整棵 B+ 树导出为可 JSON 序列化的字典结构。"""
        return {
            "order": self._order,
            "unique": self._unique,
            "root": _serialize_node(self._root),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BPlusTree:
        """从 `to_dict()` 生成的字典结构恢复重建 BPlusTree 实例。"""
        if not isinstance(data, dict):
            raise DatabaseError("Serialized BPlusTree data must be a dict")

        order = data.get("order", 32)
        unique = data.get("unique", False)
        tree = cls(order=order, unique=unique)

        raw_root = data.get("root")
        if raw_root is None:
            raise DatabaseError("Corrupted BPlusTree data: missing 'root'")

        leaves: list[BPlusLeafNode] = []
        entry_count = 0
        distinct_keys = 0

        def validate_sorted_keys(raw_keys: list[Any], node_label: str) -> list[Any]:
            validated: list[Any] = []
            for idx, key in enumerate(raw_keys):
                if key is None:
                    raise DatabaseError(
                        f"Corrupted BPlusTree: {node_label} key cannot be None"
                    )
                key_kind = tree._validate_key_for_tree(key)
                if tree._key_kind is None:
                    tree._key_kind = key_kind
                if idx > 0 and not (validated[idx - 1] < key):
                    raise DatabaseError(
                        f"Corrupted BPlusTree: {node_label} keys must be strictly sorted"
                    )
                validated.append(key)
            return validated

        def build_node(
            raw_node: Any, is_root: bool
        ) -> tuple[BPlusLeafNode | BPlusInternalNode, int, Any, Any]:
            nonlocal entry_count, distinct_keys

            if not isinstance(raw_node, dict):
                raise DatabaseError("Corrupted BPlusTree node: must be a dict")
            node_type = raw_node.get("type")
            raw_keys = raw_node.get("keys")
            if not isinstance(raw_keys, list):
                raise DatabaseError("Corrupted BPlusTree node: 'keys' must be a list")
            if len(raw_keys) > tree._max_keys:
                raise DatabaseError(
                    f"Corrupted BPlusTree node: key count {len(raw_keys)} exceeds max {tree._max_keys}"
                )

            if node_type == "leaf":
                raw_values = raw_node.get("values")
                if not isinstance(raw_values, list) or len(raw_values) != len(raw_keys):
                    raise DatabaseError(
                        "Corrupted BPlusTree leaf: 'values' length must match 'keys'"
                    )
                if not is_root and not raw_keys:
                    raise DatabaseError("Corrupted BPlusTree: non-root leaf cannot be empty")

                keys = validate_sorted_keys(raw_keys, "leaf")
                values: list[list[RID]] = []
                for idx, key in enumerate(keys):
                    raw_bucket = raw_values[idx]
                    if not isinstance(raw_bucket, list) or not raw_bucket:
                        raise DatabaseError(
                            "Corrupted BPlusTree: leaf value bucket must be a non-empty list"
                        )
                    if unique and len(raw_bucket) > 1:
                        raise DatabaseError(
                            f"Corrupted unique BPlusTree: multiple RIDs for key {key!r}"
                        )

                    bucket: list[RID] = []
                    for raw_rid in raw_bucket:
                        if not isinstance(raw_rid, (list, tuple)) or len(raw_rid) != 2:
                            raise DatabaseError(
                                f"Corrupted BPlusTree RID payload: {raw_rid!r}"
                            )
                        page_id, slot_id = raw_rid
                        if (
                            isinstance(page_id, bool)
                            or not isinstance(page_id, int)
                            or isinstance(slot_id, bool)
                            or not isinstance(slot_id, int)
                        ):
                            raise DatabaseError(
                                f"Corrupted BPlusTree RID coordinates: {raw_rid!r}"
                            )
                        rid = RID(page_id=page_id, slot_id=slot_id)
                        rid_pos = bisect_left(bucket, rid)
                        if rid_pos < len(bucket) and bucket[rid_pos] == rid:
                            raise DatabaseError(
                                f"Corrupted BPlusTree: duplicate RID {rid!r} in bucket"
                            )
                        bucket.insert(rid_pos, rid)

                    values.append(bucket)
                    entry_count += len(bucket)
                    distinct_keys += 1

                leaf_node = BPlusLeafNode(keys=keys, values=values)
                leaves.append(leaf_node)
                min_key = keys[0] if keys else None
                max_key = keys[-1] if keys else None
                return leaf_node, 1, min_key, max_key

            if node_type == "internal":
                raw_children = raw_node.get("children")
                if (
                    not raw_keys
                    or not isinstance(raw_children, list)
                    or len(raw_children) != len(raw_keys) + 1
                ):
                    raise DatabaseError(
                        "Corrupted BPlusTree internal node: invalid keys/children structure"
                    )

                sep_keys = validate_sorted_keys(raw_keys, "internal")

                children: list[BPlusLeafNode | BPlusInternalNode] = []
                expected_height: int | None = None
                subtree_min: Any = None
                subtree_max: Any = None
                prev_child_max: Any = None
                for idx, raw_child in enumerate(raw_children):
                    child_node, child_height, child_min, child_max = build_node(
                        raw_child, is_root=False
                    )
                    if expected_height is None:
                        expected_height = child_height
                    elif child_height != expected_height:
                        raise DatabaseError(
                            "Corrupted BPlusTree: unbalanced leaf depth across children"
                        )
                    if idx == 0:
                        subtree_min = child_min
                    else:
                        sep_key = sep_keys[idx - 1]
                        if not (prev_child_max < sep_key <= child_min):
                            raise DatabaseError(
                                "Corrupted BPlusTree: child keys violate separator order"
                            )
                    prev_child_max = child_max
                    subtree_max = child_max
                    children.append(child_node)

                internal_node = BPlusInternalNode(keys=sep_keys, children=children)
                assert expected_height is not None
                return internal_node, expected_height + 1, subtree_min, subtree_max

            raise DatabaseError(f"Corrupted BPlusTree node type: {node_type!r}")

        root_node, height, _, _ = build_node(raw_root, is_root=True)
        for idx in range(len(leaves) - 1):
            leaves[idx].next_leaf = leaves[idx + 1]
            leaves[idx + 1].prev_leaf = leaves[idx]

        tree._root = root_node
        tree._head_leaf = leaves[0]
        tree._height = height
        tree._entry_count = entry_count
        tree._distinct_keys = distinct_keys
        return tree
