from collections.abc import Callable
import operator
from typing import Any
from sqlglot import exp

from touchdb.catalog import Row, TableSchema, Value
from touchdb.errors import DatabaseError

type Evaluator = Callable[[Row], Value]

_COMPARATORS: dict[type[exp.Expression], Callable[[Any, Any], bool]] = {
    exp.EQ: operator.eq,
    exp.NEQ: operator.ne,
    exp.LT: operator.lt,
    exp.LTE: operator.le,
    exp.GT: operator.gt,
    exp.GTE: operator.ge,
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


def compile_expression(node: exp.Expression, schema: TableSchema) -> Evaluator:
    """将 SQLGlot 语法树节点编译为针对指定表结构执行的 Evaluator 函数。"""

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
        inner = compile_expression(node.this, schema)

        def eval_neg(row: Row) -> Value:
            val = inner(row)
            if val is None:
                return None
            if type(val) in (int, float):
                return -val
            raise DatabaseError(f"无法对非数值类型取负: {val}")

        return eval_neg

    # 3. 列引用（通过表结构不区分大小写匹配列下标）
    if isinstance(node, exp.Column):
        if node.args.get("db") or node.args.get("catalog"):
            raise DatabaseError(f"不支持带数据库前缀的列引用: {node}")
        if node.table and node.table.lower() != schema.name.lower():
            raise DatabaseError(f"未知的表名引用: '{node.table}'")
        col_index = schema.column_index(node.name)
        return lambda row: row[col_index]

    # 4. 括号节点
    if isinstance(node, exp.Paren):
        return compile_expression(node.this, schema)

    # 5. 逻辑取反 NOT（三值逻辑）
    if isinstance(node, exp.Not):
        inner = compile_expression(node.this, schema)

        def eval_not(row: Row) -> Value:
            val = truth(inner(row))
            if val is None:
                return None
            return not val

        return eval_not

    # 6. 逻辑与 AND（根据 SQL 三值逻辑真值表）
    if isinstance(node, exp.And):
        left = compile_expression(node.this, schema)
        right = compile_expression(node.expression, schema)

        def eval_and(row: Row) -> Value:
            left_val = truth(left(row))
            right_val = truth(right(row))
            # 只要有一侧为 False，结果必然为 False
            if left_val is False or right_val is False:
                return False
            # 两侧都为 True，结果才为 True
            if left_val is True and right_val is True:
                return True
            # 其他情况（True AND None, None AND None）结果为 UNKNOWN (None)
            return None

        return eval_and

    # 7. 逻辑或 OR（根据 SQL 三值逻辑真值表）
    if isinstance(node, exp.Or):
        left = compile_expression(node.this, schema)
        right = compile_expression(node.expression, schema)

        def eval_or(row: Row) -> Value:
            left_val = truth(left(row))
            right_val = truth(right(row))
            # 只要有一侧为 True，结果必然为 True
            if left_val is True or right_val is True:
                return True
            # 两侧都为 False，结果才为 False
            if left_val is False and right_val is False:
                return False
            # 其他情况（False OR None, None OR None）结果为 UNKNOWN (None)
            return None

        return eval_or

    # 8. 空值判断（IS NULL / IS NOT NULL）
    if isinstance(node, exp.Is):
        if not isinstance(node.expression, exp.Null):
            raise DatabaseError(f"不支持的 IS 表达式: {node}")
        inner = compile_expression(node.this, schema)
        is_not = bool(node.args.get("is_not"))

        def eval_is_null(row: Row) -> Value:
            val = inner(row)
            is_null = val is None
            return (not is_null) if is_not else is_null

        return eval_is_null

    # 9. 比较运算（=, !=, <, <=, >, >=）
    comparator = _COMPARATORS.get(type(node))
    if comparator is not None:
        left = compile_expression(node.this, schema)
        right = compile_expression(node.expression, schema)

        def eval_comparison(row: Row) -> Value:
            left_val = left(row)
            right_val = right(row)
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

        return eval_comparison

    raise DatabaseError(f"不支持的表达式类型: {type(node).__name__} ({node})")
