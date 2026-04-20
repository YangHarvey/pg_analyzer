# PostgreSQL 热点字段分析原型

在无真实业务流量时，通过 **demo 造数 + 模拟 workload**，结合 **pg_stat_statements** 与 **SQL 中的 JSONB 访问模式**，输出 JSONB 子字段热点排名。

## 环境准备

### Conda（推荐）

```bash
conda create -n hotspot python=3.10 -y
conda activate hotspot
cd /path/to/hotspot_analyzer
pip install -r requirements.txt
```

### PostgreSQL：开启 pg_stat_statements

在 `postgresql.conf` 中（或通过 `ALTER SYSTEM`）设置：

```text
shared_preload_libraries = 'pg_stat_statements'
```

重启 PostgreSQL 后，本仓库的 `schema.sql` 会执行 `CREATE EXTENSION IF NOT EXISTS pg_stat_statements;`。

> 若当前用户无建扩展权限，请用超级用户执行一次 `CREATE EXTENSION pg_stat_statements;`。

### 连接串

默认见 `config.py` 中的 `Config.PG_DSN`，可按环境修改：

```text
dbname=postgres user=postgres password=postgres host=localhost port=5432
```

## 安装依赖

```bash
pip install -r requirements.txt
```

依赖：`psycopg2-binary`、`pglast`。

## 运行 demo

```bash
python main.py demo
```

流程：重置 `pg_stat_statements` → 建 `orders(info jsonb)` → 插入 `DEMO_ROW_COUNT` 条 JSONB → 按固定次数执行 4 类 SELECT → 分析并打印热点。

指定输出条数：

```bash
python main.py demo --topk 10
```

## 仅分析（不造数）

在已有负载写入 `pg_stat_statements` 后：

```bash
python main.py analyze
python main.py analyze --topk 10
```

## 示例输出

```text
orders.info.customer.city            calls=200     score=xxx  hot
orders.info.payment.status           calls=120     score=xxx  hot
orders.info.customer.id              calls=80      score=xxx  candidate
orders.info.customer.vip             calls=20      score=xxx  cold
```

（`score` 为 `calls × mean_exec_time × 位置权重`，WHERE 子句权重为 1.5。）

## 模块说明

| 文件 | 作用 |
|------|------|
| `main.py` | `demo` / `analyze` 入口 |
| `config.py` | DSN、阈值、demo 行数 |
| `db.py` | 连接 |
| `demo.py` | 建表、插数、workload、重置统计 |
| `collector.py` | 读取 `pg_stat_statements` |
| `parser.py` | `pglast` 解析封装 |
| `extractor.py` | 从 SQL 抽取 JSONB 路径（`->` / `->>` / `#>` / `#>>` / `jsonb_extract_path_text`） |
| `scorer.py` | 聚合得分与 hot/candidate/cold |
| `repo.py` | 写入 `hotspot_fields` |
| `models.py` | 数据类 |
| `schema.sql` | 扩展与结果表 |

## 说明

本原型只做 **负载观测 + 路径抽取 + 统计聚合**，不包含查询重写、Planner Hook、自动建索引、列存等能力。
