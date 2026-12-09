"""可直接展示给命令行用户的数据库错误定义。"""


class DatabaseError(Exception):
    """SQL 语法无效、功能不支持或数据库文件不可用时抛出的异常。"""
