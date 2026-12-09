<div align="center">

<img src="assets/logo.png" width="120" alt="TouchDB Logo" />

# TouchDB

**用纯 Python 从零构建的轻量级教学关系型数据库引擎**

SQLGlot 语法解析 · 4KB 槽页存储 · 火山模型连接算子

<p>
  <img src="https://img.shields.io/badge/Python-3.13+-0F1B38?style=flat-square&logo=python&logoColor=white" alt="Python 3.13+" />
  <img src="https://img.shields.io/badge/Parser-SQLGlot_28.0.0-0096C7?style=flat-square" alt="SQLGlot 28.0.0" />
  <img src="https://img.shields.io/badge/Storage-4KB_Slotted_Page-1D6FE8?style=flat-square" alt="4KB Slotted Page" />
  <img src="https://img.shields.io/badge/Tests-92_passed-0284C7?style=flat-square" alt="92 tests passed" />
</p>

</div>

---

## 为什么做

想象一位助教要管理全校几千条学生选课与成绩记录：起步阶段把整张表塞进一个 JSON 文件固然省事，可一旦经常新增、修改或删除其中几条记录，每次都要把整份文件重新写一遍，读写开销随之飙升。而在大型工业数据库里，页式存储、缓冲淘汰和查询算子调度又层层封装在庞大的 C/C++ 代码库中，初学者很难一眼看清数据落盘与执行的真实过程。

**TouchDB** 让数据库核心机制变得可见、可测、可调试：词法与语法解析交给开源的 `SQLGlot`，其余的元数据管理、4KB 槽页存储以及查询算子流水线全部使用结构清晰的 Python 3.13 代码手工实现，既能跑通真实的命令行 SQL 读写，又让每一层存储与执行原理一目了然。

---

## 做了什么

| 模块 | 核心体验 | 你能得到什么 |
| :--- | :--- | :--- |
| **交互终端与 SQL 前端**<br>(`__main__.py`, `parser.py`, `database.py`) | 支持交互式命令行（多行输入、表格排版、`.quit`/`.exit` 退出）及 `-e` 单句执行；打通 `CREATE TABLE`、`DROP TABLE`、`SHOW TABLES`、`DESCRIBE`、`INSERT`、`SELECT`、`UPDATE`、`DELETE` 全链路。 | 像使用标准轻量数据库一样直接建表、插数、更新、条件筛选与别名投影，重启后表结构与记录持久保留。 |
| **表达式与三值逻辑**<br>(`execution/expressions.py`) | 支持算术运算（`+ - * / %`）、比较运算、逻辑组合（`AND` / `OR` / `NOT`）、`IS NULL` / `IS NOT NULL`、`LIKE`（含 `ESCAPE`）、`IN`、`BETWEEN` 以及完整的 SQL 三值逻辑求值。 | 妥善处理空值参与判断时的边界情况，同时在类型混比时给出明确报错。 |
| **4KB 槽页分页存储**<br>(`storage/`) | 每张表独立保存为 `.tdb` 定长 4KB 页文件，页内采用 8 字节页头 + 4 字节槽位目录 + 逆向记录区；行记录采用紧凑 UTF-8 JSON 编码，直接按页号定位读写。 | 极简清晰的 4KB 分页落盘与空槽复用，仅 3 个核心存储文件，易于理解与调试。 |
| **查询规划与连接算子引擎**<br>(`planner/`, `execution/`) | 打通 `Scan`、`Filter`、`Project`、`NestedLoopJoin` 与 `HashJoin` 全链路；等值连接自动选用哈希连接，非等值/笛卡尔连接自动选用嵌套循环连接。 | 端到端支持多表 `INNER / LEFT / CROSS JOIN`、逗号连接、自连接、表别名、`t.*` 展开及 `WHERE` 条件过滤。 |

---

## 怎么做的

TouchDB 的整体架构自上而下分为四层，每一层职责单一、边界分明：

```text
SQL 输入 ──▶ SQLGlot 语法解析 ──▶ Planner 绑定与范围校验 ──▶ Execution 迭代器流水线
                                                                        │
             磁盘文件 (.tdb / catalog.json) ◀────── 4KB 槽页表堆 ◀───────┘
```

- **4KB 槽页就像一页双头书写的活页纸**：每页固定 4096 字节，最前面 8 字节页头记清页号、槽数和空闲边界；随后 4 字节一条的“槽位目录”从前往后记录每行数据的位置，紧凑 UTF-8 JSON 编码的行数据则从页尾向中间逆向生长。删除记录会留下可复用的空槽位，更新采用简洁的删旧插新策略，尾页写满时直接在文件末尾追加新页。
- **火山模型算子像流水线接力**：各执行算子基于 Python 迭代器按行向下游传递数据，顺序扫描、两阶段哈希连接、嵌套循环连接、条件过滤和表达式投影各自保持独立清晰的实现逻辑。
- **渐进式演进**：项目从最初的“单表 JSON 全量读写”起步跑通端到端命令行，随后演进为 4KB 槽页分页存储以及多表连接算子，每一次升级都附带独立单元测试回归验证。

---

## 做的效果如何

- **92 项单元测试全数通过**：项目共包含 9 个独立测试文件（涵盖表堆与目录、4KB 槽页与 JSON 行编解码、多表连接、作用域解析以及端到端 SQL 执行），运行全量测试耗时约 **0.5 秒**。
- **紧密可靠的页面规格**：单页固定 **4096 字节**，页头仅 **8 字节**、单条槽位仅 **4 字节**，单条记录最高可容纳 **4084 字节**，支持空槽复用。
- **轻量纯粹的源码结构**：全部核心实现集中在 `src/touchdb/` 下的 **22 个 Python 文件**中，运行时除 `sqlglot==28.0.0` 外仅依赖 Python 标准库，阅读和二次扩展成本极低。

---

## 快速体验

### 环境准备

需要 Python **3.13+** 与 [uv](https://docs.astral.sh/uv/) 包管理工具。

### 安装与启动

```sh
# 1. 同步依赖环境
uv sync

# 2. 启动交互式命令行（默认将数据保存在 ./data，可通过 --data-dir 指定目录）
uv run touchdb
```

也可以直接使用模块方式启动：`uv run python -m touchdb`。

### 示例 SQL 会话

进入 `touchdb>` 提示符后，每条语句以分号 `;` 结束（支持换行输入，输入 `.quit` 或 `.exit` 退出）：

```sql
CREATE TABLE students (id INTEGER NOT NULL, name TEXT, score REAL);
INSERT INTO students VALUES (1, '小明', 85.5), (2, '小红', 92);
INSERT INTO students (id, name) VALUES (3, '小李');
SELECT name, score FROM students WHERE score >= 90;
UPDATE students SET score = 95.0 WHERE id = 1;
SELECT id, name, score AS final_score FROM students WHERE score IS NOT NULL;
SHOW TABLES;
DESCRIBE students;
```

直接执行单条 SQL：

```sh
uv run touchdb -e "SELECT id, name, score FROM students WHERE score >= 90;"
```

### 运行全量测试

```sh
uv run python -m unittest discover -s tests -v
```

### 延伸资料

- 项目配置与入口定义：[pyproject.toml](pyproject.toml)
- 数据库主控入口：[database.py](src/touchdb/database.py)
- 4KB 槽页与表堆存储：[storage/](src/touchdb/storage/)
- 查询绑定与执行计划：[planner/](src/touchdb/planner/)
- 迭代器执行算子：[execution/](src/touchdb/execution/)
- 课程任务要求与报告模板：[第三类课程大作业.pdf](docs/第三类课程大作业.pdf)

---

## 项目成员

<table>
  <tr>
    <td align="center" width="180">
      <a href="https://github.com/tianma-afk">
        <img src="https://avatars.githubusercontent.com/u/183824852?v=4" width="68" alt="Xiangbo Sun" />
      </a>
      <br />
      <strong>Xiangbo Sun</strong>
      <br />
      <a href="https://github.com/tianma-afk">@tianma-afk</a>
    </td>
    <td>
      独立设计与实现 TouchDB 全栈模块，包括 4KB 槽页存储引擎、火山模型连接执行算子及 92 项单元测试。
    </td>
  </tr>
</table>
