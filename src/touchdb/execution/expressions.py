from collections.abc import Callable
from functools import lru_cache
import operator
import re
from typing import Any, Protocol
from sqlglot import exp

from touchdb.catalog import Row, Value
from touchdb.errors import DatabaseError
from touchdb.parser import check_arguments

type Evaluator = Callable[[Row], Value]


class ColumnResolver(Protocol):
    """能把列引用解析成行内下标的对象，TableSchema（单表）和 Scope（多表）都满足。"""

    def resolve_column(self, table_name: str | None, column_name: str) -> int: ...


_COMPARATORS: dict[type[exp.Expression], Callable[[Any, Any], bool]] = {
    exp.EQ: operator.eq,
    exp.NEQ: operator.ne,
    exp.LT: operator.lt,
    exp.LTE: operator.le,
    exp.GT: operator.gt,
    exp.GTE: operator.ge,
}

_ARITHMETIC_OPS: dict[type[exp.Expression], Callable[[Any, Any], int | float]] = {
    exp.Add: operator.add,
    exp.Sub: operator.sub,
    exp.Mul: operator.mul,
    exp.Div: operator.truediv,
    exp.Mod: operator.mod,
}


def _ensure_comparable(left_value: Value, right_value: Value) -> None:
    """校验两个非空值是否允许比较，防止 bool 与 int/float 发生隐式相等误判。"""
    left_type = type(left_value)
    right_type = type(right_value)

    # Python 中 bool 是 int 的子类（True == 1, False == 0），必须显式拦截跨类型比较
    if left_type is bool or right_type is bool:
        if left_type is not right_type:
            raise DatabaseError(
                f"比较类型不匹配: '{left_type.__name__}' 与 '{right_type.__name__}'"
            )
        return

    # 允许 INTEGER 与 REAL 之间相互比较
    if left_type in (int, float) and right_type in (int, float):
        return

    if left_type is right_type:
        return

    raise DatabaseError(
        f"比较类型不匹配: '{left_type.__name__}' 与 '{right_type.__name__}'"
    )


def truth(value: Value) -> bool | None:
    """根据 SQL 三值逻辑 判断值。

    返回值：
        True: 值为真。
        False: 值为假。
        None: 值为 NULL（未知 UNKNOWN）。
    """
    if value is None:
        return None
    return bool(value)


def _three_valued_and(left_val: bool | None, right_val: bool | None) -> bool | None:
    """按 SQL 三值逻辑计算 AND 真值。"""
    # 只要有一侧为 False，结果必然为 False
    if left_val is False or right_val is False:
        return False
    # 两侧都为 True，结果才为 True
    if left_val is True and right_val is True:
        return True
    # 其他情况（True AND None, None AND None）结果为 UNKNOWN (None)
    return None


def _three_valued_or(left_val: bool | None, right_val: bool | None) -> bool | None:
    """按 SQL 三值逻辑计算 OR 真值。"""
    # 只要有一侧为 True，结果必然为 True
    if left_val is True or right_val is True:
        return True
    # 两侧都为 False，结果才为 False
    if left_val is False and right_val is False:
        return False
    # 其他情况（False OR None, None OR None）结果为 UNKNOWN (None)
    return None


def _eval_binary_comparison(
    comparator: Callable[[Any, Any], bool],
    left_val: Value,
    right_val: Value,
) -> bool | None:
    """执行单个二元比较并处理 SQL 三值 NULL 语义。"""
    # 在 SQL 中，任何值与 NULL 比较结果均为 UNKNOWN (None)
    if left_val is None or right_val is None:
        return None
    _ensure_comparable(left_val, right_val)
    try:
        return comparator(left_val, right_val)
    except TypeError as error:
        raise DatabaseError(
            f"比较类型不匹配: '{type(left_val).__name__}' 与 '{type(right_val).__name__}'"
        ) from error

# 将正则编译进行缓存，避免每次扫描都进行重复编译
# SELECT * FROM users WHERE name LIKE '张%'
# 假如users表有1000万行，name列有1000万条数据，每次扫描都要编译正则表达式，性能会很差
# 转义字符情况：name LIKE 'a\%b' ESCAPE '\'
@lru_cache(maxsize=256)
def _compile_like_regex(pattern: str, escape_char: str | None) -> re.Pattern[str]:
    """将 SQL LIKE 模式转换为 Python 中对应的正则表达式。"""
    regex_parts: list[str] = []
    index = 0
    length = len(pattern)
    while index < length:
        ch = pattern[index]
        if escape_char is not None and ch == escape_char:
            if index + 1 >= length:
                # 如果转义符在末尾，抛出异常，转移字符如"\"
                raise DatabaseError("LIKE 模式中的转义符不能位于末尾")
            regex_parts.append(re.escape(pattern[index + 1]))
            index += 2
            continue
        if ch == "%":
            regex_parts.append(".*")
        elif ch == "_":
            regex_parts.append(".")
        else:
            regex_parts.append(re.escape(ch))
        index += 1
    return re.compile("".join(regex_parts), re.DOTALL)

def _compile_like(
    like_node: exp.Like,
    resolver: ColumnResolver,
    escape_node: exp.Expression | None = None,
) -> Evaluator:
    """把 SQL 中的 LIKE 语法转换为对应的求值器。"""
    # name like '张%'
    check_arguments(like_node, {"this", "expression"})
    # 列的求值器 text_eval = lambda row: row[0]
    text_evaluator = compile_expression(like_node.this, resolver)
    # 模式的求值器 pattern_eval = lambda row: '张%'
    pattern_evaluator = compile_expression(like_node.expression, resolver)
    # 转义字符的求值器 escape_eval = lambda row: '\'
    escape_evaluator = (
        compile_expression(escape_node, resolver) if escape_node is not None else None
    )

    def evaluate_like(row: Row) -> Value:
        """计算LIKE条件的函数，接受一行数据，返回True、False或None。"""
        text_value = text_evaluator(row)
        pattern_value = pattern_evaluator(row)
        escape_value = escape_evaluator(row) if escape_evaluator is not None else None
        if text_value is None or pattern_value is None:
            return None
        # name LIKE '张%'
        # name LIKE '张%' ESCAPE NULL
        if escape_evaluator is not None and escape_value is None:
            return None

        if type(text_value) is not str or type(pattern_value) is not str:
            raise DatabaseError("LIKE 运算仅支持字符串类型")
        if escape_evaluator is not None:
            if type(escape_value) is not str or len(escape_value) != 1:
                raise DatabaseError("LIKE ESCAPE 必须为单个字符串字符")

        regex = _compile_like_regex(
            pattern_value, escape_value if escape_evaluator is not None else None
        )
        return regex.fullmatch(text_value) is not None

    return evaluate_like


def compile_expression(node: exp.Expression, resolver: ColumnResolver) -> Evaluator:
    """将 SQLGlot 语法树节点转换为 Evaluator 函数，列引用交给 resolver 解析成行内下标。"""

    # 1. 常量字面量
    if isinstance(node, exp.Literal):
        if node.is_string:
            str_val = node.this
            return lambda row: str_val
        if node.is_number:
            try:
                num_val = int(node.this)
            except ValueError:
                num_val = float(node.this)
            return lambda row: num_val
        val = node.this
        return lambda row: val

    if isinstance(node, exp.Boolean):
        bool_val = node.this if isinstance(node.this, bool) else str(node.this).lower() == "true"
        return lambda row: bool_val

    if isinstance(node, exp.Null):
        return lambda row: None

    # 2. 负数运算（例如 -10, -3.14）
    if isinstance(node, exp.Neg):
        inner = compile_expression(node.this, resolver)

        def eval_neg(row: Row) -> Value:
            val = inner(row)
            if val is None:
                return None
            if type(val) in (int, float):
                return -val
            raise DatabaseError(f"无法对非数值类型取负: {val}")

        return eval_neg

    # 3. 列引用（由 resolver 解析成行内下标）
    if isinstance(node, exp.Column):
        if node.args.get("db") or node.args.get("catalog"):
            raise DatabaseError(f"不支持带数据库前缀的列引用: {node}")
        col_index = resolver.resolve_column(node.table, node.name)
        return lambda row: row[col_index]

    # 4. 括号节点
    if isinstance(node, exp.Paren):
        return compile_expression(node.this, resolver)

    # 5. 逻辑取反 NOT（三值逻辑）
    if isinstance(node, exp.Not):
        inner = compile_expression(node.this, resolver)

        def evaluate_not(row: Row) -> Value:
            val = truth(inner(row))
            if val is None:
                return None
            return not val

        return evaluate_not

    # 6. 逻辑与 AND（根据 SQL 三值逻辑真值表）
    if isinstance(node, exp.And):
        left = compile_expression(node.this, resolver)
        right = compile_expression(node.expression, resolver)

        def evaluate_and(row: Row) -> Value:
            left_val = truth(left(row))
            right_val = truth(right(row))
            return _three_valued_and(left_val, right_val)

        return evaluate_and

    # 7. 逻辑或 OR（根据 SQL 三值逻辑真值表）
    if isinstance(node, exp.Or):
        left = compile_expression(node.this, resolver)
        right = compile_expression(node.expression, resolver)

        def evaluate_or(row: Row) -> Value:
            left_val = truth(left(row))
            right_val = truth(right(row))
            return _three_valued_or(left_val, right_val)

        return evaluate_or

    # 8. 空值判断（IS NULL / IS NOT NULL）
    if isinstance(node, exp.Is):
        if not isinstance(node.expression, exp.Null):
            raise DatabaseError(f"不支持的 IS 表达式: {node}")
        inner = compile_expression(node.this, resolver)
        is_not = bool(node.args.get("is_not"))

        def evaluate_is_null(row: Row) -> Value:
            val = inner(row)
            is_null = val is None
            return (not is_null) if is_not else is_null

        return evaluate_is_null

    # 9. 算术运算（+, -, *, /, %）
    arithmetic_op = _ARITHMETIC_OPS.get(type(node))
    if arithmetic_op is not None:
        if isinstance(node, exp.Div):
            check_arguments(node, {"this", "expression", "typed", "safe"})
        else:
            check_arguments(node, {"this", "expression"})
        left = compile_expression(node.this, resolver)
        right = compile_expression(node.expression, resolver)

        def evaluate_arithmetic(row: Row) -> Value:
            left_val = left(row)
            right_val = right(row)
            if left_val is None or right_val is None:
                return None
            # Python 中 bool 是 int 的子类，必须显式阻止布尔值参与算术运算
            if type(left_val) is bool or type(right_val) is bool:
                raise DatabaseError("布尔类型不能参与算术运算")
            if type(left_val) not in (int, float) or type(right_val) not in (int, float):
                raise DatabaseError(
                    f"算术运算类型不匹配: '{type(left_val).__name__}' 与 '{type(right_val).__name__}'"
                )
            if isinstance(node, (exp.Div, exp.Mod)) and right_val == 0:
                raise DatabaseError("除数不能为零")
            try:
                return arithmetic_op(left_val, right_val)
            except ZeroDivisionError as error:
                raise DatabaseError("除数不能为零") from error

        return evaluate_arithmetic

    # 10. 模式匹配 LIKE（含带 ESCAPE 子句的写法；NOT LIKE 由外层 Not 处理）
    if isinstance(node, exp.Escape):
        check_arguments(node, {"this", "expression"})
        if not isinstance(node.this, exp.Like):
            raise DatabaseError(f"不支持的 ESCAPE 表达式: {node}")
        return _compile_like(node.this, resolver, node.expression)

    if isinstance(node, exp.Like):
        return _compile_like(node, resolver)

    # 11. 集合成员判断 IN（NOT IN 由外层 Not 取反，自动延续三值逻辑）
    if isinstance(node, exp.In):
        check_arguments(node, {"this", "expressions"})
        left = compile_expression(node.this, resolver)
        item_evaluators = tuple(
            compile_expression(item, resolver) for item in (node.expressions or ())
        )

        def evaluate_in(row: Row) -> Value:
            left_val = left(row)
            if left_val is None:
                return None

            has_null = False
            matched = False
            for item_eval in item_evaluators:
                item_val = item_eval(row)
                if item_val is None:
                    has_null = True
                    continue
                _ensure_comparable(left_val, item_val)
                if left_val == item_val:
                    matched = True

            if matched:
                return True
            if has_null:
                return None
            return False

        return evaluate_in

    # 12. 范围判断 BETWEEN（等价于 low <= x AND x <= high 的三值逻辑）
    if isinstance(node, exp.Between):
        check_arguments(node, {"this", "low", "high"})
        low_node = node.args.get("low")
        high_node = node.args.get("high")
        if low_node is None or high_node is None:
            raise DatabaseError(f"无效的 BETWEEN 表达式: {node}")

        target = compile_expression(node.this, resolver)
        low = compile_expression(low_node, resolver)
        high = compile_expression(high_node, resolver)

        def evaluate_between(row: Row) -> Value:
            target_val = target(row)
            low_val = low(row)
            high_val = high(row)
            lower_ok = _eval_binary_comparison(operator.le, low_val, target_val)
            upper_ok = _eval_binary_comparison(operator.le, target_val, high_val)
            return _three_valued_and(lower_ok, upper_ok)

        return evaluate_between

    # 13. 比较运算（=, !=, <, <=, >, >=）
    comparator = _COMPARATORS.get(type(node))
    if comparator is not None:
        left = compile_expression(node.this, resolver)
        right = compile_expression(node.expression, resolver)

        def evaluate_comparison(row: Row) -> Value:
            return _eval_binary_comparison(comparator, left(row), right(row))

        return evaluate_comparison

    raise DatabaseError(f"不支持的表达式类型: {type(node).__name__} ({node})")
