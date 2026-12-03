# PostgreSQL 复杂数据类型异构索引自动推荐系统

面向 PostgreSQL 复杂数据类型（标量、JSONB、复合类型、数组、范围类型、空间类型、全文检索与稀疏列）的异构索引自动推荐引擎，完整实现 6 步闭环流水线：

1. **工作负载与元数据采集**（`workload.py`、`catalog.py`、`extractor.py`）：支持 SQL 文件与 `pg_stat_statements` 双源加载，基于 `pglast` AST 提取标量、复合类型 `(col).field`、JSONB 链、数组、范围、文本前缀、排序与连接谓词，采集 `pg_class`/`pg_attribute`/`pg_stats` 统计。
2. **异构候选生成与四要素语义剪枝**（`candidate_gen.py`、`relevance.py`）：覆盖 11 条访问方法映射规则（B-Tree、稀疏部分索引、`text_pattern_ops`、BRIN、GIN `jsonb_path_ops`/`jsonb_ops`、GiST、SP-GiST、表达式与复合索引），构建稀疏语义关联矩阵 \(A(i,q)\)，剪枝率达 **92.8%**。
3. **双通道收益估计与访问方法校正**（`whatif.py`、`proxy_estimator.py`、`calibrator.py`）：按 `HypoPG` 能力矩阵自动分流 What-if 通道（B-Tree/Hash/BRIN）与类型感知 Proxy 通道（GIN/GiST/SP-GiST，亦支持 `--all-proxy` 全代理模式），并施加访问方法特征校正 \(G_t\)。
4. **多保真度采样校准**（`sampler.py`、`calibrator.py`）：在事务内构建可复现 `TABLESAMPLE SYSTEM (p) REPEATABLE (seed)` 临时样本沙箱，每类访问方法抽 top-\(k\) 代表索引真实物化测量延迟、体量、构建耗时与 `SAVEPOINT` 回滚写开销，计算 \(\delta_t = \text{median}(B_{\text{obs}} / \hat{B})\) 统一校准。
5. **多维代价建模与预算约束贪心选择**（`selector.py`）：综合存储、构建与写维护三维代价 \(C_{\text{total}} = \alpha C_{\text{storage}} + \beta C_{\text{build}} + \gamma C_{\text{maint}}\)（稀疏部分索引按 \(1 - \text{null\_frac}\) 折扣写维护），支持常规净收益模式（\(G - C_{\text{total}}\)）与严格预算性价比模式（\(G / (1 + C_{\text{total}})\)）。

---

## 环境要求

- **Python**: 3.10+
- **PostgreSQL**: 15+
- **PostgreSQL 扩展**：
  - `hypopg`（推荐安装，用于 B-Tree / BRIN / Hash What-if 通道；若环境未安装，可传 `--all-proxy` 运行全代理模式）
  - `pg_stat_statements`（可选，仅在使用 `--from-pgss` 从系统视图读取负载时需要）

### 安装 Python 依赖

```bash
pip install -r requirements.txt
```

如需运行百万行基准数据生成脚本，还需安装 `numpy`：

```bash
pip install -r benchmark/requirements_v3.txt
```

### 配置数据库连接

优先通过环境变量 `PG_DSN` 或 CLI 参数 `--dsn` 指定连接串（无需修改源码）：

```bash
export PG_DSN="dbname=materials_bench user=postgres password=<YOUR_PASSWORD> host=127.0.0.1 port=5432"
```

---

## 评测中心快速验收（百万行查询延迟 < 1s）

### 1. 准备 100 万行基准测试表 `materials_bench_v3`

```bash
# 建表（含复合类型、JSONB、数组、数值范围、稀疏列、时间序列列）
psql -h 127.0.0.1 -U postgres -d materials_bench -f benchmark/materials_bench_schema_v3.sql

# 生成并导入 1,000,000 行基准数据（固定随机种子 0.42 可复现）
python3 benchmark/materials_bench_data_v3_gen.py \
    --host 127.0.0.1 --db materials_bench --user postgres --password <YOUR_PASSWORD> \
    --rows 1000000 --seed 0.42
```

### 2. 一键端到端验收（推荐 + 真实建索引 + 延迟实测与 < 1s 校验）

```bash
python3 main.py evaluate \
    --dsn "$PG_DSN" \
    --workload benchmark/materials_bench_workload_selected.sql \
    --drop-existing \
    --write-profile read-heavy \
    --sample-pct 5.0 \
    --repeats 3 \
    --threshold-ms 1000 \
    --json-out outputs/eval_1m_report.json
```

该命令会自动完成以下闭环并在全部查询中位延迟 `< 1000 ms` 时返回退出码 `0`：
1. 测量无索引基线延迟（每条查询 1 次预热 + 3 次正式执行取中位数）；
2. 运行 6 步异构索引自动推荐；
3. 真实执行推荐出的异构 `CREATE INDEX` DDL 并 `ANALYZE`；
4. 重新测量全部 22 条查询中位延迟、输出加速比与索引命中计划，校验是否全部低于阈值。

---

## 常用推荐命令

```bash
# 仅推荐并导出可执行 DDL 与 JSON 报告（不修改数据库）
python3 main.py recommend \
    --dsn "$PG_DSN" \
    --workload benchmark/materials_bench_workload_selected.sql \
    --write-profile read-heavy \
    --sample-pct 5.0 \
    --output-ddl outputs/recommended_indexes.sql \
    --json-out outputs/recommend_report.json

# 严格存储预算模式（自动启用 Score_ratio 性价比贪心，偏向 BRIN / 部分索引 / 紧凑 GIN）
python3 main.py recommend --dsn "$PG_DSN" --budget-mb 200 --write-profile read-heavy --sample-pct 5.0

# 推荐并直接在目标库建索引
python3 main.py recommend --dsn "$PG_DSN" --write-profile read-heavy --apply

# 无 HypoPG 环境全代理模式
python3 main.py recommend --dsn "$PG_DSN" --all-proxy --sample-pct 5.0

# 直接从 pg_stat_statements 读取在线工作负载
python3 main.py recommend --dsn "$PG_DSN" --from-pgss --table materials_bench_v3
```

### Python 编程接口

```python
from pathlib import Path
from pg_advisor import get_conn, load_workload_from_sql_file, recommend_indexes

conn = get_conn("dbname=materials_bench user=postgres password=... host=127.0.0.1 port=5432")
queries = load_workload_from_sql_file(Path("benchmark/materials_bench_workload_selected.sql"))
bundle = recommend_indexes(conn, queries, write_profile="read-heavy", sample_percent=5.0)
for s in bundle.selection.selected:
    print(s.candidate.ddl)
conn.close()
```

---

## 仓库结构

```text
pg_analyzer/
├── main.py                      # 统一 CLI 入口（recommend / evaluate）
├── pg_advisor/                  # 异构索引推荐核心引擎包
│   ├── __init__.py              # 对外公共 API 导出
│   ├── config.py                # 连接配置与算法参数
│   ├── db.py                    # PostgreSQL 连接管理
│   ├── models.py                # 全流程领域数据模型
│   ├── parser.py                # pglast SQL 解析封装
│   ├── workload.py              # SQL 文件 / pg_stat_statements 工作负载加载
│   ├── catalog.py               # pg_class / pg_attribute / pg_stats 元数据采集
│   ├── extractor.py             # 基于 pglast AST 的复杂类型谓词提取
│   ├── candidate_gen.py         # 11 条访问方法映射规则与多候选生成
│   ├── relevance.py             # 四要素语义剪枝与稀疏关联矩阵 A(i,q)
│   ├── whatif.py                # HypoPG What-if 通道封装与 Proxy 接口
│   ├── sampler.py               # 可复现 TABLESAMPLE SYSTEM 临时样本沙箱
│   ├── proxy_estimator.py       # 类型感知 Proxy 收益估计器
│   ├── calibrator.py            # 访问方法校正 G_t 与多保真度采样校准 δ_t
│   ├── selector.py              # 三维代价模型与预算约束迭代贪心选择
│   └── pipeline.py              # 6 步完整闭环编排
├── benchmark/                   # 基准建表、百万级数据生成与 22 条精选查询集
├── tests/                       # 离线单元测试（无需数据库）
├── requirements.txt
└── README.md
```

## 运行单元测试

```bash
python3 tests/test_phase1.py
python3 tests/test_phase2.py
python3 tests/test_phase3.py
```
