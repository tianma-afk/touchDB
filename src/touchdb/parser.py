"""SQLGlot owns SQL tokenization and parsing, not string splitting."""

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
        raise DatabaseError(f"Invalid SQL: {error}") from error
    if len(statements) != 1:
        raise DatabaseError("Please execute exactly one SQL statement at a time")
    return statements[0]


def is_complete(sql: str) -> bool:
    """A semicolon inside a string or comment does not end REPL input."""
    try:
        tokens = Tokenizer(dialect="sqlite").tokenize(sql)
    except SqlglotError:
        return False
    return bool(tokens and tokens[-1].token_type == TokenType.SEMICOLON)


def check_arguments(node: exp.Expression, allowed: set[str]) -> None:
    """Reject unsupported clauses instead of silently ignoring them."""
    for key, value in node.args.items():
        if value is not None and value is not False and value != [] and key not in allowed:
            raise DatabaseError(f"Unsupported SQL option: {key}")
