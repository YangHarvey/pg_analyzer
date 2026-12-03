# PostgreSQL 异构索引自动推荐系统

面向 PostgreSQL 复杂数据类型（标量、JSONB、复合类型、数组、范围类型、空间类型、全文检索与稀疏列）的异构索引自动推荐系统，完整实现 6 步闭环流水线：

1. **工作负载与元数据采集**（`workload.py`、`catalog.py`、`extractor.py`）：支持 SQL 文件与 `pg_stat_statements` 双源输入，基于 `pglast` AST 提取标量、复合类型 `(col).field`、JSONB 链、数组、范围、文本前缀、排序与连接谓词，并结合 `pg_class`/`pg_attribute`/`pg_stats` 采集物理页数、`null_frac`、`n_distinct` 与 `correlation`。
2. **异构候选生成与四要素语义剪枝**（`candidate_gen.py`、`relevance.py`）：覆盖 11 条访问方法映射规则（B-Tree、部分索引、`text_pattern_ops`、BRIN、GIN `jsonb_path_ops`/`jsonb_ops`、GiST、SP-GiST、表达式与复合索引），构建「数据类型 × 操作符 × 操作符类 × 谓词形态」稀疏关联矩阵 $A(i,q)$，在 1000 万行基准负载上剪枝率达 **92.8%**。
3. **双通道收益估计与访问方法校正**（`whatif.py`、`proxy_estimator.py`、`calibrator.py`）：依据 `HypoPG` 能力矩阵自动分流 What-if 通道（B-Tree/Hash/BRIN）与 Proxy 通道（GIN/GiST/SP-GiST，亦支持 `--all-proxy` 全代理模式），并施加访问方法特征校正 $G_t$。
4. **多保真度采样校准**（`sampler.py`、`calibrator.py`）：在事务内构建可复现 `TABLESAMPLE SYSTEM (p) REPEATABLE (seed)` 临时样本沙箱，对每类访问方法选 top-$k$ 代表索引物化实测延迟、体量、构建耗时与 `SAVEPOINT` 回滚写开销，计算 $\delta_t = \text{median}(B_{\text{obs}} / \hat{B})$ 统一校准全部候选。
5. **多维代价建模与预算约束贪心选择**（`selector.py`）：综合存储、构建与写维护三维代价 $C_{\text{total}} = \alpha C_{\text{storage}} + \beta C_{\text{build}} + \gamma C_{\text{maint}}$（对稀疏部分索引按 $1 - \text{null\_frac}$ 折扣写维护），迭代贪心选择异构索引组合，支持无上限净收益模式（$G - C_{\text{total}}$）与严格预算性价比模式（$G / (1 + C_{\text{total}})$），并动态重算边际收益消除同列冗余。

## 快速开始

### 异构索引推荐（推荐入口）

```bash
# 1. 宽松预算 + 读密集负载（隐藏现有物理索引，模拟无索引基线）
python main.py recommend --ignore-existing --write-profile read-heavy

# 2. 严格存储预算 1500 MB（自动切换 Score_ratio 性价比模式，偏向 BRIN / 部分索引 / 紧凑 GIN）
python main.py recommend --ignore-existing --budget-mb 1500 --write-profile read-heavy

# 3. 写密集负载（自动抑制高写代价索引，按写放大权衡 GiST vs SP-GiST）
python main.py recommend --ignore-existing --write-profile write-heavy

# 4. 仅限前 7 个索引 + 无 HypoPG 全代理模式
python main.py recommend --ignore-existing --max-indexes 7 --all-proxy

# 5. 直接从 pg_stat_statements 推荐
python main.py recommend --source pg_stat_statements --budget-mb 2000
```

常用参数：
- `--sql-file PATH`：SQL 工作负载路径（默认 `benchmark/materials_bench_workload_selected.sql`）
- `--budget-mb FLOAT`：存储预算上限（MB），设置后自动切换为性价比 `Score_ratio` 模式
- `--max-indexes INT`：最大推荐索引数量
- `--write-profile {read-heavy,balanced,write-heavy,pg_stat}`：写负载配置（或用 `--lambda-ins/--lambda-upd/--lambda-del` 自定义）
- `--alpha / --beta / --gamma`：存储 / 构建 / 写维护三维权重（默认 `1.0 / 5.0 / 1.0`）
- `--sample-pct FLOAT` / `--top-k INT`：采样比例与每类访问方法实测代表数（默认 `1.0%` / `2`）
- `--all-proxy` / `--no-calibrate` / `--ignore-existing` / `--show-candidates`

### 兼容旧版入口（demo / analyze）

## 环境准备

### Conda（推荐）

```bash
conda create -n pg_analyzer python=3.10 -y
conda activate pg_analyzer
cd /path/to/pg_analyzer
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

Benchmark 使用 `benchmark/` 里的 materials_bench_v3（1000 万行，seed `0.42`）。库 `materials_bench` 里已经有这张表时，直接跑 workload：

```bash
python main.py demo
python main.py demo --topk 15 --repeats 1
```

流程：确认 `materials_bench_v3` 已有数据 → 重置 `pg_stat_statements` → 执行 `benchmark/materials_bench_workload_selected.sql` 的 22 条查询 → 分析并输出索引推荐。这 22 条是在 1000 万行上、建好索引后中位响应时间低于 1 秒的子集。

表是空的时候，按 `benchmark/README.md` 生成数据，不要在 demo 里重建这张表：

```bash
pip install -r benchmark/requirements_v3.txt
psql -h 127.0.0.1 -U postgres -d materials_bench -f benchmark/materials_bench_schema_v3.sql
python3 benchmark/materials_bench_data_v3_gen.py --host 127.0.0.1 --db materials_bench --user postgres --password yangshiming --rows 10000000 --seed 0.42
```

## 仅分析（不造数）

在已有负载写入 `pg_stat_statements` 后：

```bash
python main.py analyze
python main.py analyze --topk 10
```

## 示例输出

```text
============================================================
  复合类型自适应索引推荐报告
============================================================

候选路径: 20 | 推荐索引: 0

跳过 (净收益为负):
   - properties — 索引维护成本高于查询收益
   - elements — 索引维护成本高于查询收益
   - wavelength_range — 索引维护成本高于查询收益
```

## 索引类型决策规则

| 字段类型 / 操作符 | 推荐索引 |
|------------------|---------|
| 标量 + `=`/`>`/`<`/`LIKE`/`IN`/`BETWEEN` | B-tree |
| `@>`/`&&`/`<@`/`?`/`?|`/`?&` | GIN |
| 数组类型 / jsonb / tsvector | GIN |
| geometry / geography / point / box | GiST |
| 兜底 | B-tree |

## 写放大系数

| 索引类型 | W_AMP |
|---------|-------|
| B-tree | 1.0 |
| Hash | 1.0 |
| GIN | 4.0 |
| GiST | 2.0 |
| BRIN | 0.1 |

## 模块说明

| 文件 | 作用 |
|------|------|
| `main.py` | `recommend`（6 步异构推荐闭环）/ `demo` / `analyze` CLI 入口 |
| `config.py` | DSN、候选生成规则、校准与多维代价权重配置 |
| `models.py` | 完整数据结构（谓词、候选、收益估计、采样实测、多维代价、推荐结果） |
| `catalog.py` | `pg_class` / `pg_attribute` / `pg_stats` / 现有索引元数据采集 |
| `workload.py` | SQL 文件与 `pg_stat_statements` 双源工作负载加载 |
| `extractor.py` | 基于 `pglast` AST 的复杂类型谓词、排序与连接提取 |
| `candidate_gen.py` | 11 条访问方法映射规则与多候选生成器（含 What-if 能力分流） |
| `relevance.py` | 四要素语义剪枝与稀疏关联矩阵 $A(i,q)$ |
| `whatif.py` | `HypoPG` What-if 通道封装（含边际差分与索引隐藏） |
| `sampler.py` | 可复现 `TABLESAMPLE SYSTEM` 临时样本沙箱 |
| `proxy_estimator.py` | 类型感知 Proxy 收益估计器（GIN/GiST/SP-GiST 及全代理模式） |
| `calibrator.py` | 访问方法校正 $G_t$ 与多保真度 top-$k$ 采样校准 $\delta_t$ |
| `selector.py` | 三维代价模型 $C_{\text{total}}$ 与预算约束迭代贪心选择器 |
| `db.py` / `demo.py` / `benchmark/` | 数据库连接与 `materials_bench_v3` 基准负载 |
| `test_cost_model.py` / `test_phase1.py` / `test_phase2.py` / `test_phase3.py` | 各阶段单元测试 |

## 运行测试

```bash
python test_cost_model.py
python test_phase1.py
python test_phase2.py
python test_phase3.py
```

## 与旧版（JSONB 热点物化推荐）的差异

| 维度 | 旧版 | 新版 |
|------|------|------|
| 输入 | 仅 JSONB `->` 操作符 | JSONB + 复合类型 `(col).field` |
| 决策标签 | materialize / watch / skip | create_index / skip |
| 输出 | 物化列建议 | CREATE INDEX DDL |
| 维护成本 | 固定 | 带索引类型写放大系数 |
| presence 估计 | jsonb_path_exists 采样 | pg_stats null_frac 优先 |
