"""Tests for Day 7 Part 1: B+ tree index data structure."""

from __future__ import annotations

from collections import defaultdict
import json
import random
from typing import Any
import unittest

from touchdb.errors import DatabaseError
from touchdb.index import BPlusInternalNode, BPlusLeafNode, BPlusTree
from touchdb.storage import RID


class TestBPlusTree(unittest.TestCase):
    """验证自研 B+ 树在多级分裂、叶链表、唯一约束、删除重平衡与序列化中的正确性。"""

    def _assert_tree_invariants(self, tree: BPlusTree) -> None:
        """递归校验 B+ 树的所有结构不变量与双向叶链表顺序。"""
        stats = tree.stats()
        self.assertEqual(stats["order"], tree.order)
        self.assertEqual(stats["unique"], tree.unique)
        self.assertEqual(stats["height"], tree.height)
        self.assertEqual(stats["entry_count"], len(tree))
        self.assertEqual(
            tree.node_count(),
            int(stats["leaf_count"]) + int(stats["internal_count"]),
        )

        if len(tree) == 0:
            self.assertEqual(tree.height, 1)
            self.assertIsInstance(tree.root, BPlusLeafNode)
            self.assertIs(tree.head_leaf, tree.root)
            self.assertEqual(tree.root.keys, [])
            self.assertEqual(tree.root.values, [])
            self.assertIsNone(tree.root.prev_leaf)
            self.assertIsNone(tree.root.next_leaf)
            self.assertEqual(stats["distinct_keys"], 0)
            self.assertEqual(stats["leaf_count"], 1)
            self.assertEqual(stats["internal_count"], 0)
            return

        dfs_leaves: list[BPlusLeafNode] = []
        leaf_depths: list[int] = []
        leaf_count = 0
        internal_count = 0
        entry_count = 0
        distinct_keys = 0
        max_keys = tree.order - 1
        min_leaf_keys = tree.order // 2
        min_internal_keys = (tree.order - 1) // 2

        def walk(
            node: BPlusLeafNode | BPlusInternalNode, depth: int, is_root: bool
        ) -> tuple[Any, Any]:
            nonlocal leaf_count, internal_count, entry_count, distinct_keys
            if isinstance(node, BPlusLeafNode):
                leaf_count += 1
                leaf_depths.append(depth)
                self.assertEqual(len(node.keys), len(node.values))
                self.assertLessEqual(len(node.keys), max_keys)
                if is_root:
                    self.assertGreaterEqual(len(node.keys), 1)
                else:
                    self.assertGreaterEqual(len(node.keys), min_leaf_keys)
                for idx in range(len(node.keys)):
                    if idx > 0:
                        self.assertLess(node.keys[idx - 1], node.keys[idx])
                    bucket = node.values[idx]
                    self.assertGreater(len(bucket), 0)
                    if tree.unique:
                        self.assertEqual(len(bucket), 1)
                    for rid_idx in range(1, len(bucket)):
                        self.assertLess(bucket[rid_idx - 1], bucket[rid_idx])
                    entry_count += len(bucket)
                    distinct_keys += 1
                dfs_leaves.append(node)
                return node.keys[0], node.keys[-1]

            self.assertIsInstance(node, BPlusInternalNode)
            internal_count += 1
            self.assertEqual(len(node.children), len(node.keys) + 1)
            self.assertLessEqual(len(node.keys), max_keys)
            if is_root:
                self.assertGreaterEqual(len(node.keys), 1)
            else:
                self.assertGreaterEqual(len(node.keys), min_internal_keys)
            for idx in range(1, len(node.keys)):
                self.assertLess(node.keys[idx - 1], node.keys[idx])

            child_bounds = [
                walk(child, depth + 1, is_root=False) for child in node.children
            ]
            for idx, sep_key in enumerate(node.keys):
                _, left_max = child_bounds[idx]
                right_min, _ = child_bounds[idx + 1]
                self.assertLess(left_max, sep_key)
                self.assertLessEqual(sep_key, right_min)
            return child_bounds[0][0], child_bounds[-1][1]

        walk(tree.root, depth=1, is_root=True)
        self.assertTrue(all(depth == tree.height for depth in leaf_depths))
        self.assertEqual(stats["leaf_count"], leaf_count)
        self.assertEqual(stats["internal_count"], internal_count)
        self.assertEqual(stats["entry_count"], entry_count)
        self.assertEqual(stats["distinct_keys"], distinct_keys)

        # 校验叶节点双向链表与深度优先左到右叶序列完全一致
        chain_leaves: list[BPlusLeafNode] = []
        current: BPlusLeafNode | None = tree.head_leaf
        prev_node: BPlusLeafNode | None = None
        while current is not None:
            self.assertIs(current.prev_leaf, prev_node)
            chain_leaves.append(current)
            prev_node = current
            current = current.next_leaf
        self.assertEqual(len(chain_leaves), len(dfs_leaves))
        for chain_leaf, dfs_leaf in zip(chain_leaves, dfs_leaves):
            self.assertIs(chain_leaf, dfs_leaf)

    def _oracle_range(
        self,
        oracle: dict[Any, set[RID]],
        low: Any = None,
        high: Any = None,
        include_low: bool = True,
        include_high: bool = True,
    ) -> list[tuple[Any, RID]]:
        expected: list[tuple[Any, RID]] = []
        for key in sorted(oracle):
            if low is not None:
                if include_low and key < low:
                    continue
                if not include_low and key <= low:
                    continue
            if high is not None:
                if include_high and key > high:
                    continue
                if not include_high and key >= high:
                    continue
            for rid in sorted(oracle[key]):
                expected.append((key, rid))
        return expected

    def test_init_empty_tree_null_and_type_guards(self) -> None:
        for bad_order in [0, 1, 2, -4, True, False, "4"]:
            with self.subTest(order=bad_order):
                with self.assertRaises(DatabaseError):
                    BPlusTree(order=bad_order)  # type: ignore[arg-type]

        with self.assertRaises(DatabaseError):
            BPlusTree(order=4, unique="yes")  # type: ignore[arg-type]

        tree = BPlusTree(order=4)
        self._assert_tree_invariants(tree)
        self.assertEqual(tree.size, 0)
        self.assertEqual(tree.search(10), [])
        self.assertEqual(tree.search(None), [])
        self.assertEqual(tree.range_search(), [])
        self.assertEqual(tree.range_search(10, 5), [])
        self.assertEqual(list(tree.iter_all()), [])
        self.assertFalse(tree.delete(10))
        self.assertFalse(tree.delete(None))

        # None 键在插入与删除时忽略，NaN 抛出异常
        tree.insert(None, RID(0, 1))
        self.assertEqual(len(tree), 0)
        with self.assertRaises(DatabaseError):
            tree.insert(float("nan"), RID(0, 2))

        # 防止 bool 与 int/float 混比误判，以及 str 与数值混用
        tree.insert(1, RID(0, 1))
        tree.insert(0, RID(0, 2))
        for bad_key in [True, False, "1"]:
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(DatabaseError):
                    tree.insert(bad_key, RID(0, 3))
                with self.assertRaises(DatabaseError):
                    tree.search(bad_key)
                with self.assertRaises(DatabaseError):
                    tree.delete(bad_key)
                with self.assertRaises(DatabaseError):
                    tree.range_search(low=bad_key)

        with self.assertRaises(DatabaseError):
            tree.insert(2, "not-a-rid")  # type: ignore[arg-type]

        # 布尔类型键自身可正常建树，但不与 int 混淆
        bool_tree = BPlusTree(order=3)
        bool_tree.insert(True, RID(1, 0))
        bool_tree.insert(False, RID(1, 1))
        self.assertEqual(bool_tree.search(False), [RID(1, 1)])
        self.assertEqual(bool_tree.search(True), [RID(1, 0)])
        with self.assertRaises(DatabaseError):
            bool_tree.search(1)
        with self.assertRaises(DatabaseError):
            bool_tree.insert(0, RID(1, 2))

    def test_small_order_multilevel_splits_and_range_oracle(self) -> None:
        rng = random.Random(20261128)

        for order in [3, 4, 5]:
            for mode in ["ascending", "descending", "shuffled"]:
                with self.subTest(order=order, mode=mode):
                    tree = BPlusTree(order=order)
                    oracle: dict[int, set[RID]] = defaultdict(set)

                    if mode == "ascending":
                        items = [(idx // 2, RID(idx // 30, idx % 30)) for idx in range(600)]
                    elif mode == "descending":
                        items = [
                            ((599 - idx) // 2, RID(idx // 30, idx % 30))
                            for idx in range(600)
                        ]
                    else:
                        # 包含大量乱序键、同键不同 RID 与重复 (key, RID) 幂等插入
                        items = [
                            (rng.randint(0, 260), RID(idx // 25, idx % 25))
                            for idx in range(800)
                        ]
                        items.extend(items[:30])
                        rng.shuffle(items)

                    for key, rid in items:
                        tree.insert(key, rid)
                        oracle[key].add(rid)

                    self.assertGreater(tree.height, 2)
                    self._assert_tree_invariants(tree)

                    # 验证 iter_all 与排序参照完全一致
                    self.assertEqual(list(tree.iter_all()), self._oracle_range(oracle))

                    # 验证等值查询、未命中查询以及返回拷贝隔离性
                    for probe in range(-5, 310):
                        expected = sorted(oracle.get(probe, set()))
                        actual = tree.search(probe)
                        self.assertEqual(actual, expected)
                    hit_copy = tree.search(next(iter(oracle)))
                    hit_copy.append(RID(999, 999))
                    self.assertNotIn(RID(999, 999), tree.search(next(iter(oracle))))

                    # 验证开闭区间、单侧无界与 low > high 范围扫描
                    sorted_keys = sorted(oracle)
                    bounds = [
                        (None, None),
                        (sorted_keys[0], None),
                        (None, sorted_keys[-1]),
                        (sorted_keys[10], sorted_keys[60]),
                        (sorted_keys[10] - 1, sorted_keys[60] + 1),
                        (sorted_keys[25], sorted_keys[25]),
                        (sorted_keys[80], sorted_keys[20]),
                        (-100, -10),
                        (9999, 10000),
                    ]
                    for low, high in bounds:
                        for inc_low in [True, False]:
                            for inc_high in [True, False]:
                                actual_range = tree.range_search(
                                    low=low,
                                    high=high,
                                    include_low=inc_low,
                                    include_high=inc_high,
                                )
                                expected_range = self._oracle_range(
                                    oracle,
                                    low=low,
                                    high=high,
                                    include_low=inc_low,
                                    include_high=inc_high,
                                )
                                self.assertEqual(actual_range, expected_range)

    def test_string_and_float_keys(self) -> None:
        str_tree = BPlusTree(order=4)
        words = [
            "pear", "apple", "orange", "banana", "grape", "melon", "peach",
            "kiwi", "plum", "cherry", "张三", "李四", "王五", "赵六", "apple",
        ]
        str_oracle: dict[str, set[RID]] = defaultdict(set)
        for idx, word in enumerate(words):
            rid = RID(0, idx)
            str_tree.insert(word, rid)
            str_oracle[word].add(rid)

        self._assert_tree_invariants(str_tree)
        self.assertEqual(str_tree.search("apple"), [RID(0, 1), RID(0, 14)])
        self.assertEqual(str_tree.search("不存在"), [])
        self.assertEqual(
            str_tree.range_search("banana", "orange", include_low=False, include_high=True),
            self._oracle_range(
                str_oracle, "banana", "orange", include_low=False, include_high=True
            ),
        )

        float_tree = BPlusTree(order=4)
        float_oracle: dict[float | int, set[RID]] = defaultdict(set)
        numeric_keys: list[float | int] = [
            -3.5, 0, 1.25, 1, 2.5, -0.75, 10.0, 4.125, -12.5, 3.0, 7.75, 1.0
        ]
        for idx, key in enumerate(numeric_keys):
            rid = RID(1, idx)
            float_tree.insert(key, rid)
            float_oracle[key].add(rid)

        self._assert_tree_invariants(float_tree)
        self.assertEqual(float_tree.search(1), [RID(1, 3), RID(1, 11)])
        self.assertEqual(float_tree.search(1.0), [RID(1, 3), RID(1, 11)])
        self.assertEqual(
            float_tree.range_search(-1.0, 3.0, include_low=True, include_high=False),
            self._oracle_range(
                float_oracle, -1.0, 3.0, include_low=True, include_high=False
            ),
        )

    def test_unique_index_enforces_uniqueness_and_allows_reinsert_after_delete(self) -> None:
        tree = BPlusTree(order=4, unique=True)
        for idx in range(50):
            tree.insert(idx * 2, RID(idx // 10, idx % 10))

        self._assert_tree_invariants(tree)
        with self.assertRaises(DatabaseError) as ctx:
            tree.insert(20, RID(99, 1))
        self.assertIn("Duplicate key 20 violates unique index", str(ctx.exception))

        # 即便传入相同 RID，在唯一索引中也视为键重复冲突
        with self.assertRaises(DatabaseError):
            tree.insert(20, RID(1, 0))

        # 删除冲突键后可再次插入新 RID
        self.assertTrue(tree.delete(20))
        tree.insert(20, RID(99, 1))
        self.assertEqual(tree.search(20), [RID(99, 1)])
        self._assert_tree_invariants(tree)

    def test_delete_single_rid_whole_key_empty_and_reinsert(self) -> None:
        rng = random.Random(778899)

        for order in [3, 4, 5]:
            with self.subTest(order=order):
                tree = BPlusTree(order=order)
                oracle: dict[int, set[RID]] = defaultdict(set)
                pairs: list[tuple[int, RID]] = []
                for idx in range(450):
                    key = rng.randint(0, 140)
                    rid = RID(idx // 20, idx % 20)
                    tree.insert(key, rid)
                    oracle[key].add(rid)
                    pairs.append((key, rid))

                self._assert_tree_invariants(tree)
                self.assertFalse(tree.delete(99999))
                existing_key = next(iter(oracle))
                self.assertFalse(tree.delete(existing_key, RID(888, 888)))

                # 交替执行单 RID 删除与整键删除，逐步删空整棵树
                rng.shuffle(pairs)
                for step, (key, rid) in enumerate(pairs):
                    if key not in oracle:
                        self.assertFalse(tree.delete(key, rid))
                        continue
                    if step % 7 == 0:
                        self.assertTrue(tree.delete(key))
                        del oracle[key]
                    else:
                        self.assertTrue(tree.delete(key, rid))
                        oracle[key].discard(rid)
                        if not oracle[key]:
                            del oracle[key]

                    if step % 35 == 0 or not oracle:
                        self._assert_tree_invariants(tree)
                        self.assertEqual(
                            list(tree.iter_all()), self._oracle_range(oracle)
                        )

                self.assertEqual(tree.height, 1)
                self.assertEqual(len(tree), 0)
                self.assertEqual(tree.size, 0)
                self.assertEqual(tree.node_count(), 1)
                self.assertEqual(tree.range_search(), [])

                # 删光后重新插入（含切换键类型）仍完全正常
                tree.insert("alpha", RID(0, 1))
                tree.insert("beta", RID(0, 2))
                self._assert_tree_invariants(tree)
                self.assertEqual(tree.search("alpha"), [RID(0, 1)])
                self.assertEqual(
                    tree.range_search(), [("alpha", RID(0, 1)), ("beta", RID(0, 2))]
                )

                # 多层树 clear() 后立即恢复为空树初始状态
                for num in range(40):
                    tree.insert(f"k-{num:03d}", RID(1, num))
                self.assertGreater(tree.height, 2)
                tree.clear()
                self._assert_tree_invariants(tree)
                self.assertEqual(tree.range_search(), [])

    def test_interleaved_insert_delete_and_search_fuzz(self) -> None:
        rng = random.Random(20261205)
        for order in [3, 4]:
            with self.subTest(order=order):
                tree = BPlusTree(order=order)
                oracle: dict[int, set[RID]] = defaultdict(set)
                for step in range(900):
                    key = rng.randint(0, 80)
                    rid = RID(step // 32, step % 32)
                    if step % 3 != 0 or not oracle:
                        tree.insert(key, rid)
                        oracle[key].add(rid)
                    else:
                        target_key = rng.choice(list(oracle.keys()))
                        if step % 2 == 0:
                            target_rid = next(iter(oracle[target_key]))
                            self.assertTrue(tree.delete(target_key, target_rid))
                            oracle[target_key].remove(target_rid)
                            if not oracle[target_key]:
                                del oracle[target_key]
                        else:
                            self.assertTrue(tree.delete(target_key))
                            del oracle[target_key]

                    if step % 50 == 0:
                        self._assert_tree_invariants(tree)
                        self.assertEqual(list(tree.iter_all()), self._oracle_range(oracle))
                self._assert_tree_invariants(tree)

    def test_serialization_to_dict_from_dict_and_validation(self) -> None:
        empty_tree = BPlusTree(order=5, unique=True)
        restored_empty = BPlusTree.from_dict(json.loads(json.dumps(empty_tree.to_dict())))
        self._assert_tree_invariants(restored_empty)
        self.assertEqual(restored_empty.stats(), empty_tree.stats())

        tree = BPlusTree(order=4, unique=False)
        for idx in range(120):
            tree.insert((idx * 17) % 45, RID(idx // 10, idx % 10))
        tree.delete(10)

        payload = json.loads(json.dumps(tree.to_dict()))
        restored = BPlusTree.from_dict(payload)
        self._assert_tree_invariants(restored)
        self.assertEqual(restored.stats(), tree.stats())
        self.assertEqual(list(restored.iter_all()), list(tree.iter_all()))
        self.assertEqual(restored.range_search(5, 25), tree.range_search(5, 25))

        # 验证损坏序列化输入会被拒绝
        with self.assertRaises(DatabaseError):
            BPlusTree.from_dict("bad")  # type: ignore[arg-type]
        with self.assertRaises(DatabaseError):
            BPlusTree.from_dict({"order": 4, "unique": False})
        with self.assertRaises(DatabaseError):
            BPlusTree.from_dict(
                {
                    "order": 4,
                    "unique": True,
                    "root": {
                        "type": "leaf",
                        "keys": [1],
                        "values": [[[0, 1], [0, 2]]],
                    },
                }
            )
