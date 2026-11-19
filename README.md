# TouchDB

数据库课程作业的起步版本，使用 Python 3.13 和 SQLGlot。
SQLGlot 只负责 SQL 解析；表结构管理、文件读写和查询算子由本项目实现。

## 运行

```sh
uv sync
uv run touchdb
```

也可以使用 `uv run python -m touchdb`。
默认数据目录是当前工作目录下的 `data/`，可用 `--data-dir 路径` 修改。

进入命令行后，可以依次执行（每条语句用分号结束）：

```sql
CREATE TABLE students (id INTEGER NOT NULL, name TEXT, score REAL);
INSERT INTO students VALUES (1, '小明', 85.5), (2, '小红', 92);
SELECT * FROM students;
SELECT name, score FROM students WHERE score >= 90;
INSERT INTO students (id, name) VALUES (3, '小李');
SELECT name FROM students WHERE score IS NULL;
```

输入 `.quit` 或 `.exit` 退出。退出后再启动，已保存的数据仍然存在。
也可直接执行一条 SQL：

```sh
uv run touchdb -e "SELECT * FROM students;"
```

## 目录

- `src/touchdb/__main__.py`：命令行入口。
- `parser.py`：调用 SQLGlot 解析 SQL。
- `catalog.py`：表结构和字段类型检查。
- `database.py`：协调解析、存储和查询执行。
- `storage/`：每张表一个 JSON 文件，写入时先保存临时文件，再替换旧文件。
- `execution/`：扫描、过滤、投影算子及条件表达式。
- `docs/`：作业要求及后续设计文档。
- `tests/`：暂时留空，尚未添加测试。

## 当前范围

- 支持建表、批量插入、指定插入列、全表查询和指定列查询。
- 支持 INTEGER、REAL、TEXT、BOOLEAN、NULL 和 NOT NULL。
- WHERE 支持比较、AND、OR、NOT、IS NULL、IS NOT NULL，以及括号。
- 表名和列名不区分大小写；不支持表别名和字段别名。
- 每次执行一条语句，尚不支持 JOIN、聚合、排序、索引、UPDATE、DELETE 和事务。
- 当前存储会整表读写，仅适合小数据和单进程使用；不支持并发写入。

这是功能骨架，不是最终的课程作业成品。后续应根据课程要求继续完善存储
（例如页式管理）和查询算子。
