"""连接算子"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from touchdb.catalog import Row, Value
from touchdb.errors import DatabaseError
from touchdb.execution.expressions import Evaluator, truth

type HashKey = tuple[object, ...]


class JoinType(StrEnum):
    """连接类型：INNER 只输出匹配的行，LEFT 还会输出没有匹配的左行。"""

    INNER = "INNER"
    LEFT = "LEFT"


def _condition_holds(condition: Evaluator | None, joined_row: Row) -> bool:
    """判断拼接行是否满足条件：没有条件视为满足，求值为 NULL 视为不满足。"""
    if condition is None:
        return True
    return truth(condition(joined_row)) is True


def _join_one_left_row(
    left_row: Row,
    candidate_rows: Iterable[Row],
    condition: Evaluator | None,
    join_type: JoinType,
    right_width: int,
) -> Iterator[Row]:
    """把一个左行与候选右行逐个拼接并检查条件。LEFT 连接，没有匹配时补 NULL。"""
    has_match = False
    for right_row in candidate_rows:
        joined_row = left_row + right_row
        if _condition_holds(condition, joined_row):
            has_match = True
            yield joined_row
    if not has_match and join_type == JoinType.LEFT:
        yield left_row + (None,) * right_width


@dataclass
class NestedLoopJoin:
    """嵌套循环连接算子：右表只读取一次并缓存，对每个左行遍历全部右行。"""

    left: Iterable[Row]
    right: Iterable[Row]
    # 在“左行 + 右行”拼接后的行上求值，None 表示没有条件（笛卡尔积）
    condition: Evaluator | None
    join_type: JoinType
    right_width: int

    def __iter__(self) -> Iterator[Row]:
        # 每个左行都要重新遍历右表，而上游往往只能读一遍，所以先缓存成列表
        right_rows = list(self.right)
        for left_row in self.left:
            yield from _join_one_left_row(
                left_row, right_rows, self.condition, self.join_type, self.right_width
            )


def _mark_boolean(value: Value) -> object:
    """给 bool 加上类型标记，避免 Python 里 True == 1 让布尔值匹配到数字。"""
    if type(value) is bool:
        return ("bool", value)
    return value


def _hash_key(key_evaluators: tuple[Evaluator, ...], row: Row) -> HashKey | None:
    """计算一行的哈希键，任何一个键值是 NULL 就返回 None（NULL 不等于任何值）。"""
    key_values = tuple(evaluator(row) for evaluator in key_evaluators)
    if None in key_values:
        return None
    # int 与 float 保持原样（1 与 1.0 相等且哈希相同，可以互相匹配）；
    # 文本与数字本来就不相等，在哈希表里自然匹配不上
    # 只需要多处理 bool 类型，避免 True 与 1 匹配上
    return tuple(_mark_boolean(value) for value in key_values)


@dataclass
class HashJoin:
    """哈希连接算子：读右表建哈希表，再逐个左行探测，输出顺序与左表一致。"""

    left: Iterable[Row]
    right: Iterable[Row]
    # 连接键按位置一一对应：left_keys 在左行上求值，right_keys 在右行上求值
    left_keys: tuple[Evaluator, ...]
    right_keys: tuple[Evaluator, ...]
    join_type: JoinType
    right_width: int
    # 等值条件之外剩下的 ON 条件，在“左行 + 右行”拼接后的行上求值
    extra_condition: Evaluator | None = None

    def __post_init__(self) -> None:
        if len(self.left_keys) != len(self.right_keys):
            raise DatabaseError(
                "哈希连接的左右连接键数量不一致: "
                f"{len(self.left_keys)} 与 {len(self.right_keys)}"
            )

    def __iter__(self) -> Iterator[Row]:
        hash_table = self._build_hash_table()
        for left_row in self.left:
            candidate_rows = self._find_candidates(hash_table, left_row)
            yield from _join_one_left_row(
                left_row,
                candidate_rows,
                self.extra_condition,
                self.join_type,
                self.right_width,
            )

    def _build_hash_table(self) -> dict[HashKey, list[Row]]:
        """读完右表，把连接键相同的右行放进同一个桶，桶内保持右表原有顺序。"""
        hash_table: dict[HashKey, list[Row]] = {}
        for right_row in self.right:
            key = _hash_key(self.right_keys, right_row)
            # 键里有 NULL 的右行不可能匹配任何左行，不必放进哈希表
            if key is not None:
                hash_table.setdefault(key, []).append(right_row)
        return hash_table

    def _find_candidates(
        self, hash_table: dict[HashKey, list[Row]], left_row: Row
    ) -> list[Row]:
        """取出连接键与左行相同的右行，左行的键含 NULL 或没有对应的桶时返回空列表。"""
        key = _hash_key(self.left_keys, left_row)
        if key is None:
            return []
        return hash_table.get(key, [])
