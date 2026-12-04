"""索引选择：从 WHERE 条件里找出能用索引的条件，供规划器决定是否改用 IndexScan。"""

from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import DataType, TableSchema, Value
from touchdb.index import IndexManager, TableIndex

# 每种列类型能拿来比较的常量类型；用 type() 精确匹配，避免 TRUE/FALSE 被当成整数
_COMPARABLE_TYPES = {
    DataType.INTEGER: (int, float),
    DataType.REAL: (int, float),
    DataType.TEXT: (str,),
    DataType.BOOLEAN: (bool,),
}
_OPERATORS = {exp.EQ: "=", exp.LT: "<", exp.LTE: "<=", exp.GT: ">", exp.GTE: ">="}
# 常量写在左边时（5 < age）要换成列在左边的写法（age > 5），比较符随之翻转
_FLIPPED_OPERATORS = {"=": "=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}


@dataclass(frozen=True)
class IndexAccess:
    """选定的索引访问方式：用哪个索引、扫描的键范围、依据的 WHERE 条件，以及 EXPLAIN 用的描述。"""

    index: TableIndex
    low: Value
    high: Value
    low_inclusive: bool
    high_inclusive: bool
    conditions: tuple[exp.Expression, ...]
    # 一句话描述，例如 "age >= 18 AND age < 30"
    description: str


@dataclass(frozen=True)
class _Condition:
    """一个能用索引的条件：某一列与一个常量按 operator（= < <= > >=）比较。"""

    node: exp.Expression
    # 小写的列名，方便不区分大小写地和索引列比较
    column_name: str
    operator: str
    value: Value


def _constant_value(node: exp.Expression | None) -> Value:
    """读出数字、字符串或布尔常量的值；其他写法（包括 NULL）返回 None，表示不能用于索引。"""
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Neg):
        inner_value = _constant_value(node.this)
        # bool 是 int 的子类，所以用 type() 判断，不能对 TRUE 取负
        return -inner_value if type(inner_value) in (int, float) else None
    if isinstance(node, exp.Literal) and node.is_string:
        return node.this
    if isinstance(node, exp.Literal):
        # 先按整数解析，不行再按小数；写法无效（如 1e）时当作不是常量
        for number_type in (int, float):
            try:
                return number_type(node.this)
            except ValueError:
                continue
    return None


def _column_type(
    node: exp.Expression, table_name: str, alias: str | None, schema: TableSchema
) -> DataType | None:
    """节点是这张表的列时返回列类型：没写表名，或表名等于别名或表名（不区分大小写）。"""
    if not isinstance(node, exp.Column):
        return None
    accepted_names = {table_name.lower(), (alias or "").lower()}
    if node.table and node.table.lower() not in accepted_names:
        return None
    return schema.columns[schema.column_index(node.name)].data_type


def _read_conditions(
    node: exp.Expression, table_name: str, alias: str | None, schema: TableSchema
) -> list[_Condition]:
    """把一个 WHERE 条件读成"列 比较符 常量"；索引处理不了的写法返回空列表。"""
    if isinstance(node, exp.Between):
        # BETWEEN 等价于 >= 下界 AND <= 上界，拆成两个条件
        column = node.this
        comparisons = [(">=", node.args.get("low")), ("<=", node.args.get("high"))]
    elif type(node) in _OPERATORS:
        operator = _OPERATORS[type(node)]
        column, constant = node.this, node.expression
        if not isinstance(column, exp.Column):
            column, constant, operator = constant, column, _FLIPPED_OPERATORS[operator]
        comparisons = [(operator, constant)]
    else:
        return []

    column_type = _column_type(column, table_name, alias, schema)
    if column_type is None:
        return []
    conditions: list[_Condition] = []
    for comparison_operator, constant in comparisons:
        value = _constant_value(constant)
        # 常量类型和列类型不兼容时不用索引，交给上层 Filter 去报类型不匹配的错
        if value is None or type(value) not in _COMPARABLE_TYPES[column_type]:
            return []
        conditions.append(_Condition(node, column.name.lower(), comparison_operator, value))
    return conditions


def _pick_conditions(conditions: list[_Condition], column_name: str) -> list[_Condition]:
    """从指定列的条件里挑出要用的：等值条件优先，否则下界、上界各取第一个。"""
    usable = [condition for condition in conditions if condition.column_name == column_name]
    for condition in usable:
        if condition.operator == "=":
            return [condition]
    # 同一侧有多个边界时只取第一个：WHERE 里多出来的条件仍会由上层 Filter 再过滤，
    # 所以只要索引取出的行是满足条件的行的超集，结果就是正确的
    lowers = [condition for condition in usable if condition.operator in (">", ">=")]
    uppers = [condition for condition in usable if condition.operator in ("<", "<=")]
    return lowers[:1] + uppers[:1]


def _build_access(index: TableIndex, picked: list[_Condition]) -> IndexAccess:
    """用选中的条件（一个等值，或一个下界加一个上界）组装索引访问方式。"""
    low = high = None
    low_inclusive = high_inclusive = True
    for condition in picked:
        if condition.operator in ("=", ">", ">="):
            low, low_inclusive = condition.value, condition.operator != ">"
        if condition.operator in ("=", "<", "<="):
            high, high_inclusive = condition.value, condition.operator != "<"

    # 值写成 SQL 字面量文本：字符串带引号并转义，布尔写成 TRUE / FALSE
    description = " AND ".join(
        f"{index.definition.column_name} {condition.operator} "
        f"{exp.convert(condition.value).sql(dialect='sqlite')}"
        for condition in picked
    )
    # BETWEEN 拆出的下界和上界来自同一个节点，只记一次
    nodes = [picked[0].node]
    if picked[-1].node is not picked[0].node:
        nodes.append(picked[-1].node)
    return IndexAccess(
        index, low, high, low_inclusive, high_inclusive, tuple(nodes), description
    )


def choose_index_access(
    table_name: str,
    alias: str | None,
    schema: TableSchema,
    conjuncts: list[exp.Expression],
    index_manager: IndexManager,
) -> IndexAccess | None:
    """从已按 AND 拆开的 WHERE 条件里挑出索引访问方式，没有可用条件时返回 None。"""
    conditions: list[_Condition] = []
    for node in conjuncts:
        conditions.extend(_read_conditions(node, table_name, alias, schema))

    range_access = None
    # 索引管理器按名字排序返回索引，所以优先级相同时，先遇到的就是名字靠前的
    for index in index_manager.indexes_of_table(table_name):
        picked = _pick_conditions(conditions, index.definition.column_name.lower())
        if not picked:
            continue
        access = _build_access(index, picked)
        # 等值条件优先于范围条件：碰到等值访问立刻选定，范围访问只记下第一个
        if picked[0].operator == "=":
            return access
        if range_access is None:
            range_access = access
    return range_access
