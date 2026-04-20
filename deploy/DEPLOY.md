# Cost Model 接入部署方案（给 Cursor 的工作说明）

## 背景

当前项目 `hotspot_analyzer` 已实现「热点字段识别」（Phase 0）。本次任务是在其上叠加 **Phase 1：Cost Model**，把「频繁访问的字段」升级为「值得物化的字段」。

## 本次改动总览

### 新增文件（4 个）

- `cost_model.py` — 核心决策逻辑（纯函数）
- `writeload.py` — 从 `pg_stat_user_tables` 拉表级写统计
- `presence.py` — 估计 JSONB 字段出现率（小表全表/大表采样）
- `test_cost_model.py` — Cost Model 单元测试（不依赖数据库）

### 修改文件（6 个）

- `models.py` — 新增 `WriteStats`、`FieldDecision`；`FieldAccess` 增加 `has_containment` 字段
- `config.py` — 新增 `CostModelConfig` 嵌套类
- `schema.sql` — 新增 `field_decisions` 表
- `extractor.py` — 识别 `@>` 运算符，写入 `has_containment`
- `repo.py` — 新增 `save_decisions` 函数
- `main.py` — `analyze` 流程末尾接入 Cost Model

### 不动的文件

- `collector.py`、`scorer.py`、`demo.py`、`db.py`、`parser.py`、`requirements.txt`

## 部署步骤（请 Cursor 按顺序执行）

### Step 1：备份当前项目

```bash
cp -r hotspot_analyzer hotspot_analyzer.bak.$(date +%Y%m%d)
```

### Step 2：覆盖新文件

将本包中的以下文件**直接覆盖**到项目根目录：

```
config.py
models.py
extractor.py
repo.py
main.py
schema.sql
```

### Step 3：新增文件

将以下新文件**复制**到项目根目录：

```
cost_model.py
writeload.py
presence.py
test_cost_model.py
```

### Step 4：验证单元测试

在**不连数据库**的情况下先跑 Cost Model 的单元测试：

```bash
cd hotspot_analyzer
python test_cost_model.py
```

预期输出（最后一行必须是 "All tests passed. ✓"）：

```
Running Cost Model unit tests...
  ✓ test_alpha_for_access
  ✓ test_weighted_alpha_mixes_locations
  ✓ test_decision_materialize  ...
  ✓ test_decision_skip_low_calls  ...
  ✓ test_decision_skip_no_benefit  ...
  ✓ test_decision_watch_low_confidence  ...
  ✓ test_decision_watch_low_benefit  ...

All tests passed. ✓
```

如果这一步失败，说明代码覆盖出错，**不要进入 Step 5**，先排查。

### Step 5：应用数据库 schema

新的 `schema.sql` 包含 `CREATE TABLE IF NOT EXISTS field_decisions`，已有表不会被破坏。`main.py` 启动时会自动执行该 SQL，无需手动建表。

### Step 6：跑 demo 验证端到端流程

```bash
python main.py demo --topk 10
```

预期输出大致结构（具体数值会因你机器性能不同而不同）：

```
[Hotspots]
  orders.info.customer.city                 calls=200     score=...  hot
  orders.info.payment.status                calls=120     score=...  hot
  orders.info.customer.id                   calls=80      score=...  candidate
  orders.info.customer.vip                  calls=20      score=...  cold

[Decisions]
  orders.info.customer.city                 α=0.10  saved=xxx.xms  maint=x.xms  net=+xxx.x  → materialize
      reason: net_benefit=xxx.xms ≥ threshold=1000.0ms, calls=200 ≥ materialize_min=30
  orders.info.payment.status                α=0.10  saved=xxx.xms  maint=x.xms  net=+xxx.x  → materialize (或 watch)
      reason: ...
  orders.info.customer.id                   α=0.40  saved=xxx.xms  maint=x.xms  net=+xx.x   → watch (或 skip)
      reason: ...
  orders.info.customer.vip                  α=0.40  saved=xx.xms   maint=x.xms  net=+x.x    → skip
      reason: calls=20 < materialize_min=30 (置信度不足) 或 收益未达门槛
```

### Step 7：验证数据库表

连进 PostgreSQL，检查决策结果已入库：

```sql
SELECT table_name, base_column, field_path, decision, 
       ROUND(net_benefit::numeric, 1) AS net_benefit_ms, 
       reason
FROM field_decisions
ORDER BY net_benefit DESC;
```

应该看到 4 行，每行对应一个字段的决策。

## 关键实现说明（方便排查问题）

### Cost Model 核心公式

```
saved_cost        = total_calls × avg_exec_time × (1 - α)
maintenance_cost  = C_WRITE × field_write_rate × total_calls
                  + C_STORAGE_PER_ROW × row_count
net_benefit       = saved_cost - maintenance_cost
```

### α 分层策略

| 访问类型 | α 值 | 含义  |
| --- | --- | --- |
| `@>` containment | 0.10 | shadow + btree index 加速最大（10x） |
| 普通 WHERE 过滤 | 0.20 | WHERE 上的普通 `->` / `->>` 过滤（5x） |
| SELECT 投影 | 0.40 | SELECT 列表里的抽值（2.5x） |

同一字段出现在多条 SQL 时，**按 calls 加权平均**。

### 决策分支

```
calls < WATCH_MIN_CALLS (5)           → skip (样本不足)
net_benefit ≤ 0                       → skip (无收益)
calls < MATERIALIZE_MIN_CALLS (30)    → watch (置信度不足)
net_benefit < THRESHOLD (1000ms)      → watch (收益未达门槛)
else                                  → materialize
```

### 字段写频率估计（层次 B）

```
field_write_rate = table_write_rate × presence_rate
```

- `table_write_rate`：来自 `pg_stat_user_tables`，`(n_tup_ins + n_tup_upd + n_tup_del) / elapsed_seconds`
- `presence_rate`：字段在 JSONB 中的出现率
  - 小表（`n_live_tup < 10000`）：全表 `jsonb_path_exists`
  - 大表：`TABLESAMPLE SYSTEM(1%)` 采样

## 可调参数（在 `config.py` 中）

所有敏感性分析涉及的参数都集中在 `CostModelConfig`：

```python
class CostModelConfig:
    # α（加速比倒数）
    ALPHA_WHERE_CONTAINMENT = 0.10
    ALPHA_WHERE_DEFAULT = 0.20
    ALPHA_SELECT_DEFAULT = 0.40

    # 维护成本权重
    C_WRITE = 0.1
    C_STORAGE_PER_ROW = 0.001

    # 决策阈值
    NET_BENEFIT_THRESHOLD = 1000.0
    MATERIALIZE_MIN_CALLS = 30
    WATCH_MIN_CALLS = 5

    # 出现率策略
    SMALL_TABLE_THRESHOLD = 10000
    PRESENCE_SAMPLE_PERCENT = 1.0
```

## 常见问题排查

### 问题 1：`python test_cost_model.py` 报 `ModuleNotFoundError`

原因：文件没放到项目根目录。检查 `test_cost_model.py` 与 `cost_model.py`、`models.py`、`config.py` 是否在同一层。

### 问题 2：`demo` 跑完 `[Decisions]` 段为空

可能原因：

- `pg_stat_user_tables` 里没有 `orders` 表记录（通常 demo 刚建表后就会有，但如果 autovacuum 还没跑，统计可能滞后）
- 解决：在 demo workload 后、analyze 前手动 `ANALYZE orders;`（这点 `demo.py` 里目前没加，如果频繁出现可以补）

### 问题 3：所有字段都 `skip` 或都 `materialize`

原因：demo workload 跑得太快，`mean_exec_time` 很小（<< 1ms），导致 saved_cost 很小。  
调优：

- 把 `DEMO_ROW_COUNT` 调大（如 100000），让查询耗时拉长
- 或者调低 `NET_BENEFIT_THRESHOLD`

### 问题 4：`presence_rate` 都是 0

原因：`n_live_tup` 还没更新（autovacuum 未触发）。
解决：`ANALYZE orders;` 后重跑 `python main.py analyze`。

### 问题 5：`reason` 里出现乱码

原因：终端不支持 UTF-8（reason 中含中文和 `≥`、`≤` 符号）。
解决：`export PYTHONIOENCODING=utf-8`，或把 `cost_model.py` 里 `_decide` 函数中的中文改成英文。

## 下一步工作（给 Cursor 提前知晓，当前不做）

本次**只做 Cost Model**，明确**不做**：

- shadow column 自动创建（Phase 2）
- SQL 查询重写（Phase 3）
- 端到端 benchmark（Phase 4）

Cost Model 的产出（`field_decisions` 表中 `decision='materialize'` 的字段）会作为 Phase 2 的**输入**——也就是说，下阶段的代码会读这张表决定给哪些字段建 shadow column。

所以本次务必保证：

1. `field_decisions` 表结构稳定（schema 定了就别改）
2. `decision` 字段的三个值（`materialize` / `watch` / `skip`）语义明确
3. `reason` 字段能被人类阅读（用来演示、写论文、调 bug）

## 交付验收标准

Cursor 完成部署后，应该能做到：

- [ ] `python test_cost_model.py` 全部通过
- [ ] `python main.py demo --topk 10` 正常输出两段（Hotspots + Decisions）
- [ ] 数据库里 `SELECT * FROM field_decisions;` 有数据
- [ ] 四个 demo 字段中至少有一个 `decision='materialize'`（通常是 `customer.city`）
- [ ] 修改 `config.py` 中 `NET_BENEFIT_THRESHOLD` 重跑，decision 结果应随之变化（说明参数确实生效）

## 文件清单（本包内容）

```
config.py              （覆盖）
models.py              （覆盖）
extractor.py           （覆盖）
repo.py                （覆盖）
main.py                （覆盖）
schema.sql             （覆盖）
parser.py              （同原版，仅用于补齐依赖）
cost_model.py          （新增）
writeload.py           （新增）
presence.py            （新增）
test_cost_model.py     （新增）
test_end_to_end.py     （新增，可选，用于本地无库 dry run）
```

`parser.py` 和你原项目一致，可不覆盖；本包附带仅为完整性。