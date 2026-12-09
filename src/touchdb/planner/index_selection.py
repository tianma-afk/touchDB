"""索引选择"""

from dataclasses import dataclass

from sqlglot import exp

from touchdb.catalog import DataType, TableSchema, Value
from touchdb.index import IndexManager, TableIndex

# 各列类型允许用于索引比较的常量类型
_COMPATIBLE_TYPES = {
    DataType.INTEGER: (int, float),
    DataType.REAL: (int, float),
    DataType.TEXT: (str,),
    DataType.BOOLEAN: (bool,),
}
_OPS = {exp.EQ: "=", exp.LT: "<", exp.LTE: "<=", exp.GT: ">", exp.GTE: ">="}
_FLIP = {"=": "=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}


@dataclass(frozen=True)
class IndexAccess:
    """选定的索引访问计划：索引对象、键值上下界、命中的 WHERE 节点及可读描述。"""

    index: TableIndex
    low: Value
    high: Value
    low_inclusive: bool
    high_inclusive: bool
    conditions: tuple[exp.Expression, ...]
    description: str


@dataclass(frozen=True)
class _Condition:
    """规范化后的单条可索引条件：column <op> constant。"""

    node: exp.Expression
    column_name: str  # 小写列名
    operator: str
    value: Value


def _constant_value(node: exp.Expression | None) -> Value:
    """提取数字、字符串或布尔常量；NULL 或非常量表达式返回 None（不走索引）。"""
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Neg):
        inner = _constant_value(node.this)
        return -inner if type(inner) in (int, float) else None
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        for conv in (int, float):
            try:
                return conv(node.this)
            except ValueError:
                continue
    return None


def _extract_conditions(
    node: exp.Expression, table_name: str, alias: str | None, schema: TableSchema
) -> list[_Condition]:
    """把单条 WHERE 节点解析为若干“列 比较符 常量”条件（BETWEEN 拆成 >= 和 <=）。"""
    if isinstance(node, exp.Between):
        column = node.this
        pairs = [(">=", node.args.get("low")), ("<=", node.args.get("high"))]
    elif type(node) in _OPS:
        op = _OPS[type(node)]
        column, constant = node.this, node.expression
        # 常量在左侧时（如 5 < age）翻转成列在左侧（age > 5）
        if not isinstance(column, exp.Column):
            column, constant, op = constant, column, _FLIP[op]
        pairs = [(op, constant)]
    else:
        return []

    accepted = {table_name.lower(), (alias or "").lower()}
    if not isinstance(column, exp.Column) or (column.table and column.table.lower() not in accepted):
        return []
    col_type = schema.columns[schema.column_index(column.name)].data_type

    result: list[_Condition] = []
    for op, const_node in pairs:
        value = _constant_value(const_node)
        if value is None or type(value) not in _COMPATIBLE_TYPES[col_type]:
            return []
        result.append(_Condition(node, column.name.lower(), op, value))
    return result


def _build_access(index: TableIndex, picked: list[_Condition]) -> IndexAccess:
    """根据选中的条件（单个 =，或下界+上界）组装 IndexAccess。"""
    low = high = None
    low_inc = high_inc = True
    for cond in picked:
        if cond.operator in ("=", ">", ">="):
            low, low_inc = cond.value, cond.operator != ">"
        if cond.operator in ("=", "<", "<="):
            high, high_inc = cond.value, cond.operator != "<"

    desc = " AND ".join(
        f"{index.definition.column_name} {c.operator} {exp.convert(c.value).sql(dialect='sqlite')}"
        for c in picked
    )
    # BETWEEN 拆出的两条条件共享同一个 AST 节点，去重后记录
    nodes = (picked[0].node,) if picked[-1].node is picked[0].node else (picked[0].node, picked[-1].node)
    return IndexAccess(index, low, high, low_inc, high_inc, nodes, desc)


def choose_index_access(
    table_name: str,
    alias: str | None,
    schema: TableSchema,
    conjuncts: list[exp.Expression],
    index_manager: IndexManager,
) -> IndexAccess | None:
    """在所有 AND 子条件中挑选最优索引访问：等值条件优先于范围条件，同优先级按索引名排序。"""
    conditions = [
        cond
        for node in conjuncts
        for cond in _extract_conditions(node, table_name, alias, schema)
    ]

    range_access: IndexAccess | None = None
    for index in index_manager.indexes_of_table(table_name):
        col_key = index.definition.column_name.lower()
        usable = [c for c in conditions if c.column_name == col_key]
        if not usable:
            continue

        # 优先等值查询；否则下界与上界各取第一条（其余条件仍由上层 Filter 兜底过滤）
        eq_cond = next((c for c in usable if c.operator == "="), None)
        if eq_cond is not None:
            return _build_access(index, [eq_cond])

        lowers = [c for c in usable if c.operator in (">", ">=")]
        uppers = [c for c in usable if c.operator in ("<", "<=")]
        picked = lowers[:1] + uppers[:1]
        if picked and range_access is None:
            range_access = _build_access(index, picked)

    return range_access
