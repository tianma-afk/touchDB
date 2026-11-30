"""Command-line interface and REPL for TouchDB."""

import argparse
from collections.abc import Sequence
import sys

from touchdb.database import Database, QueryResult
from touchdb.errors import DatabaseError
from touchdb.parser import is_complete


def _format_cell(value: object) -> str:
    """将单个字段值格式化为文本，NULL 统一显示为 NULL。"""
    return "NULL" if value is None else str(value)


def _format_row(values: Sequence[str], widths: list[int]) -> str:
    """按列宽左对齐拼接一行表格文本。"""
    return " | ".join(
        value.ljust(widths[index]) for index, value in enumerate(values)
    )


def format_result(result: QueryResult) -> str:
    """将 QueryResult 格式化为适合终端展示的字符串。"""
    if not result.columns:
        return result.message

    formatted_rows = [
        [_format_cell(value) for value in row] for row in result.rows
    ]
    widths = [
        max([len(column), *(len(row[index]) for row in formatted_rows)])
        for index, column in enumerate(result.columns)
    ]

    lines = [
        _format_row(result.columns, widths),
        "-+-".join("-" * width for width in widths),
    ]
    for row in formatted_rows:
        lines.append(_format_row(row, widths))

    row_count = len(result.rows)
    unit = "row" if row_count == 1 else "rows"
    lines.append(f"({row_count} {unit})")
    return "\n".join(lines)


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="touchdb",
        description="TouchDB 交互式命令行工具",
    )
    parser.add_argument(
        "--data-dir",
        default="data",
        help="数据文件目录（默认: data）",
    )
    parser.add_argument(
        "-e",
        "--execute",
        help="直接执行单条 SQL 语句并退出",
    )
    return parser


def _execute_single(data_dir: str, sql: str) -> int:
    """执行单条 SQL 语句并输出结果；出错时输出到 stderr 并返回 1。"""
    database: Database | None = None
    try:
        database = Database(data_dir)
        result = database.execute(sql)
    except DatabaseError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    finally:
        if database is not None:
            database.close()

    print(format_result(result))
    return 0


def _run_repl(data_dir: str) -> int:
    """启动交互式 REPL 循环，支持多行 SQL、.quit/.exit 与异常恢复。"""
    try:
        database = Database(data_dir)
    except DatabaseError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    buffer: list[str] = []
    try:
        while True:
            prompt = "   ...> " if buffer else "touchdb> "
            try:
                line = input(prompt)
            except (EOFError, KeyboardInterrupt):
                print()
                break

            stripped = line.strip()
            if not buffer:
                if not stripped:
                    continue
                if stripped.lower() in {".quit", ".exit"}:
                    break

            buffer.append(line)
            sql = "\n".join(buffer)
            if not is_complete(sql):
                continue

            buffer.clear()
            try:
                result = database.execute(sql)
            except DatabaseError as error:
                print(f"Error: {error}", file=sys.stderr)
            else:
                print(format_result(result))
    finally:
        database.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    """命令行主入口函数。"""
    parser = _build_argument_parser()
    args = parser.parse_args(argv)

    if args.execute is not None:
        return _execute_single(args.data_dir, args.execute)
    return _run_repl(args.data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
