"""使用 SQLGlot 负责 SQL 词法与语法解析。"""

import logging

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import Tokenizer, TokenType

from touchdb.errors import DatabaseError

# 屏蔽 SHOW TABLES 等非 SQLite 原生语句回退为 Command 时的告警输出
logging.getLogger("sqlglot").setLevel(logging.ERROR)


def parse_sql(sql: str) -> exp.Expression:
    try:
        statements = [statement for statement in sqlglot.parse(sql, read="sqlite")
                      if statement is not None]
    except SqlglotError as error:
        raise DatabaseError(f"无效的 SQL 语法: {error}") from error
    if len(statements) != 1:
        raise DatabaseError("每次只能执行一条 SQL 语句")
    return statements[0]


def is_complete(sql: str) -> bool:
    """判断输入是否构成完整 SQL（字符串或注释内的分号不会提前结束 REPL 输入）。"""
    try:
        tokens = Tokenizer(dialect="sqlite").tokenize(sql)
    except SqlglotError:
        return False
    return bool(tokens and tokens[-1].token_type == TokenType.SEMICOLON)


def check_arguments(node: exp.Expression, allowed: set[str]) -> None:
    """严格校验节点参数，遇到未支持的子句时立即报错而非静默忽略。"""
    for key, value in node.args.items():
        if value is not None and value is not False and value != [] and key not in allowed:
            raise DatabaseError(f"不支持的 SQL 子句或选项: {key}")
