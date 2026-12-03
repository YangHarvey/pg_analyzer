# materials_bench_v3 数据生成需求说明与生成方案

## 1. 目标

`materials_bench_v3` 的数据生成不只是为了填充表，而是为了服务“面向材料科学复杂结构数据的异构索引推荐 benchmark”。数据需要同时满足三类目标：

1. **科学数据语义合理**：材料类别、化学式、元素组成、晶体结构、电输运、磁性、光学属性之间应有相关性。
2. **索引实验可控**：每类索引访问模式都要有稳定、可解释的选择率，避免全部走 Seq Scan 或全部被索引轻松命中。
3. **可扩展实验**：支持 `100K / 1M / 10M` 多档规模，且生成逻辑一致，便于做 scale-up 实验。

---

## 2. 基本需求

### 2.1 数据规模

建议支持以下规模：

| 规模 | 行数 | 用途 |
|---|---:|---|
| `small` | `100,000` | 快速调试、SQL 正确性验证 |
| `medium` | `1,000,000` | 日常调参、选择率校准 |
| `large` | `10,000,000` | 正式实验主结果 |
| `xlarge` | `30M+` | 可选扩展性实验 |

生成脚本应参数化：

```bash
psql -v row_count=1000000 -v seed=0.42 -f materials_bench_data_v3.sql
```

### 2.2 可复现性

- 必须固定随机种子，例如 `setseed(0.42)`。
- 同一 `row_count` 和 `seed` 下应生成相同分布。
- 所有常量应集中配置，避免 workload 与 data generator 不一致。

### 2.3 不声明主键

`schema_v3` 中 `material_id` 使用 `IDENTITY`，但不声明 `PRIMARY KEY`。数据生成不能额外创建索引，否则会破坏 `No Index` 基线。

---

## 3. 分布设计总原则

### 3.1 禁止完美均匀分布

不能使用简单的 `gs % N` 生成所有字段，否则会导致：

- 低基数；
- 选择率过高；
- planner 正确选择 Seq Scan；
- 异构索引优势不明显。

应使用：

- Zipf-like 类别分布；
- 长尾 batch/lab/id 分布；
- 指数分布或 log-normal 数值分布；
- 类别条件分布；
- 字段间相关性。

### 3.2 必须保留字段相关性

例如：

- `material_class` 决定 `chemical_formula`；
- `chemical_formula` 决定 `elements`；
- `material_class` 影响 `crystal_system`、`space_group`；
- 电输运材料更可能有 `tmit_k`；
- 磁性材料更可能有 `curie_temp_k` / `neel_temp_k`；
- 光学材料更可能有 `emissivity_8_14um` 和 `wavelength_range = [8,14)`。

---

## 4. 材料类别分布

建议 `material_class` 使用 Zipf-like 分布：

| 类别 | 占比 | 主要用途 |
|---|---:|---|
| `钙钛矿氧化物` | 28% | 常见氧化物、高频类别 |
| `高熵合金` | 18% | 多元素数组、高密度材料 |
| `拓扑材料` | 14% | Bi/Se/Te 类查询 |
| `二维半导体` | 10% | band gap 查询 |
| `热电材料` | 9% | seebeck 查询、时间+类别查询 |
| `镍基氧化物电子相变材料` | 8% | `Ni/O`、`tmit_k`、four_probe 查询 |
| `锰基磷化物` | 5% | `Mn/P`、磁性查询 |
| `锰基硫化物` | 4% | `Mn/S`、`MnS-%` 前缀查询 |
| `红外伪装材料` | 3% | emissivity、wavelength range 查询 |
| `稀土掺杂氧化物` | 1% | 稀疏 dopant、低选择率查询 |

这个分布要保证 workload 中使用的类别都存在，尤其是：

- `镍基氧化物电子相变材料`
- `热电材料`

---

## 5. 类别到字段的映射

### 5.1 化学式、元素、结构字段

| 类别 | 主化学式 | 次化学式 | elements | crystal_system | space_group |
|---|---|---|---|---|---|
| `钙钛矿氧化物` | `SrTiO3` | `BaTiO3` | `[Sr,Ti,O]` / `[Ba,Ti,O]` | `cubic/tetragonal` | `Pm-3m/P4mm` |
| `高熵合金` | `CoCrFeVNi` | `CoCrFeVCu` | `[Co,Cr,Fe,V,Ni]` | `cubic` | `Fm-3m` |
| `拓扑材料` | `Bi2Se3` | `Sb2Te3` | `[Bi,Se]` / `[Sb,Te]` | `rhombohedral` | `R-3m` |
| `二维半导体` | `MoS2` | `WSe2` | `[Mo,S]` / `[W,Se]` | `hexagonal` | `P6_3/mmc` |
| `热电材料` | `PbTe` | `Bi2Te3` | `[Pb,Te]` / `[Bi,Te]` | `rhombohedral/cubic` | `R-3m/Fm-3m` |
| `镍基氧化物电子相变材料` | `SmNiO3` | `LaNiO3` | `[Sm,Ni,O]` / `[La,Ni,O]` | `orthorhombic` | `Pbnm` |
| `锰基磷化物` | `MnP` | `FeMnP` | `[Mn,P]` / `[Fe,Mn,P]` | `orthorhombic` | `Pnma` |
| `锰基硫化物` | `MnS` | `alpha-MnS` | `[Mn,S]` | `cubic` | `Fm-3m` |
| `红外伪装材料` | `VO2` | `V2O3` | `[V,O]` | `monoclinic` | `P2_1/c` |
| `稀土掺杂氧化物` | `LaSrMnO3` | `NdNiO3` | `[La,Sr,Mn,O]` / `[Nd,Ni,O]` | `orthorhombic` | `Pbnm` |

### 5.2 化学式编号

为了支持前缀匹配，`chemical_formula` 建议生成成：

```text
MnS-00000042
SmNiO3-00012345
LaNiO3-00012346
```

这样：

```sql
chemical_formula LIKE 'MnS-%'
```

能稳定命中 `锰基硫化物` 主变体。

---

## 6. 数组字段生成方案

### 6.1 `elements`

由材料类别决定，不能随机乱配。主变体占 70%，次变体占 30%。

### 6.2 `dopants`

`dopants` 用来制造稀疏、长尾、低选择率 GIN 查询。

| 情况 | 占比 |
|---|---:|
| 空数组 `{}` | 55% |
| 1 个常见掺杂 | 35% |
| 1 个稀有掺杂 | 8% |
| 2 个掺杂 | 2% |

掺杂元素建议分布：

| dopant | 全表目标占比 |
|---|---:|
| `Fe` | 6% |
| `Co` | 5% |
| `Ca` | 4% |
| `Sr` | 3% |
| `Ba` | 2% |
| `La` | 1% - 1.5% |
| `Nd` | 0.5% |

`dopants @> ARRAY['La']` 应成为低选择率 GIN 查询。

### 6.3 `phases`

`phases` 用来测试数组重叠：

| phase | 目标占比 |
|---|---:|
| `perovskite` | 20% - 30% |
| `spinel` | 5% - 10% |
| `rocksalt` | 10% |
| `hexagonal` | 10% |
| `rhombohedral` | 8% |
| `monoclinic` | 5% |

### 6.4 `measurement_methods`

测量方法与材料类别相关：

| 类别 | 常见方法 |
|---|---|
| 电输运材料 | `four_probe`, `hall`, `impedance` |
| 磁性材料 | `vsm`, `squid` |
| 光学材料 | `ftir`, `uv_vis` |
| 结构材料 | `xrd`, `neutron_diffraction` |

`four_probe` 不宜过高，建议 5%-10%，否则 Q14/Q34 选择率过高。

### 6.5 `cif_files`

生成格式：

```text
ICSD_000001.cif ... ICSD_999999.cif
```

建议 `ICSD_000042.cif` 只出现在约 0.1%-0.5% 行中，使 Q15 有明显 GIN 收益。

---

## 7. 数值字段生成方案

### 7.1 标量物性字段

| 字段 | 生成策略 | 非空率目标 |
|---|---|---:|
| `density` | 类别均值 + 正态扰动 | 100% |
| `band_gap_ev` | 类别条件分布，半导体较高，金属较低 | 70%-90% |
| `formation_energy` | 正态分布，少量极低值 | 80%-100% |
| `tmit_k` | 镍基氧化物、VO2 类非空 | 10%-18% |
| `curie_temp_k` | 磁性材料非空 | 10%-20% |
| `neel_temp_k` | 反铁磁材料非空 | 8%-15% |
| `seebeck_peak` | 热电材料非空 | 8%-15% |
| `resistivity_300k` | log-normal，跨数量级 | 60%-90% |
| `emissivity_8_14um` | 红外伪装材料偏高 | 8%-12% |

### 7.2 关键查询的目标选择率

| workload | 谓词 | 目标选择率 |
|---|---|---:|
| Q4 | `structure_temperature BETWEEN 290 AND 310` | 1%-5% |
| Q5 | `tmit_k > 250` | 3%-8%，但 `LIMIT` 触发 Top-K 优势 |
| Q7 | `curie_temp_k BETWEEN 250 AND 330` | 2%-6% |
| Q8 | `band_gap_ev BETWEEN 1.2 AND 1.8` | 3%-8% |
| Q20 | JSONPath `emissivity_8_14um > 0.7` | 1%-3% |

---

## 8. Range 字段生成方案

### 8.1 `temp_range`

建议中心点与 `structure_temperature` 或 `tmit_k` 相关：

```text
center = COALESCE(tmit_k, structure_temperature, 300 + noise)
width = 30 - 80 K
temp_range = [center - width / 2, center + width / 2)
```

目标：

| 查询 | 目标选择率 |
|---|---:|
| `temp_range && numrange(250, 420)` | 5%-10% |
| `temp_range @> 300` | 2%-5% |

### 8.2 `pressure_range`

压力区间要偏斜：

| 区间类型 | 占比 |
|---|---:|
| 常压/低压 `[0,1)` | 70% |
| 中压 `[1,5)` | 20% |
| 高压 `[5,20)` | 8% |
| 超高压 `[20,50)` | 2% |

目标：

| 查询 | 目标选择率 |
|---|---:|
| `pressure_range && numrange(20,50)` | 1%-3% |
| `pressure_range @> 2.5` | 5%-10% |

### 8.3 `wavelength_range`

按材料类别生成：

| 类别 | wavelength_range |
|---|---|
| 红外伪装材料 | `[8,14)` 为主 |
| 二维半导体/光学相关材料 | `[0.4,2.5)` |
| 其他材料 | 较窄随机窗口 |

目标：

| 查询 | 目标选择率 |
|---|---:|
| `wavelength_range && numrange(8,14)` | 3%-8% |

---

## 9. JSONB `properties` 生成方案

`properties` 应构造成嵌套 JSONB，不要只做扁平 key-value。

建议结构：

```json
{
  "structure": {
    "crystal_system": "orthorhombic",
    "space_group": "Pbnm",
    "group_number": 62
  },
  "electrical": {
    "tmit_k": 287.0,
    "resistivity_300k": 0.05,
    "phase_transition_mech": "Mott transition"
  },
  "magnetic": {
    "curie_temp_k": 300.0,
    "neel_temp_k": null,
    "magnetic_structure_transition": "paramagnetic-ferromagnetic"
  },
  "optical": {
    "emissivity_8_14um": 0.72,
    "transmittance_300k": 0.4
  },
  "experiment": {
    "sample_batch": "batch_0042",
    "lab_id": "lab_07",
    "instrument": "xrd",
    "measurement_method": "four_probe"
  }
}
```

生成时使用 `jsonb_strip_nulls`，避免所有行都有同样 key。

### 9.1 `sample_batch`

建议至少 1000 个 batch：

```text
batch_0001 ... batch_1000
```

其中 `batch_0042` 目标选择率：0.1%-0.3%。

### 9.2 JSONB 查询目标

| workload | 谓词 | 目标选择率 |
|---|---|---:|
| Q16 | `crystal_system = orthorhombic` | 10%-20%，可作为中高选择率对照 |
| Q17 | `sample_batch = batch_0042` | 0.1%-0.3% |
| Q18 | `phase_transition_mech = Mott transition` | 3%-8% |
| Q19 | `tmit_k > 250` | 3%-8% |
| Q20 | `emissivity_8_14um > 0.7` | 1%-3% |

---

## 10. 时间字段生成方案

### 10.1 `created_at`

`created_at` 要和物理插入顺序强相关，服务 BRIN：

```text
created_at = '2020-01-01'
           + power(gs / row_count, 2.0) * interval '1095 days'
```

特点：

- 随 `gs` 单调递增；
- 与 heap 物理顺序相关；
- 早期数据更密；
- BRIN 应该有效。

### 10.2 `updated_at`

`updated_at` 与 `created_at` 弱相关：

```text
updated_at = created_at + random interval [0, 180 days]
```

用于测试 BRIN 在弱相关字段上的效果。

---

## 11. 复合类型字段生成方案

`basic_info` 与拉平字段保持一致：

```sql
ROW(
  chemical_formula,
  macro_morphology,
  preparation_method,
  experimental_result,
  reference_count
)::bench_basic_info
```

`experiment_info` 与 JSONB 中的 `experiment` 保持一致：

```sql
ROW(
  lab_id,
  instrument,
  primary_measurement_method,
  sample_batch
)::bench_experiment_info
```

这样 Q35/Q36 可以测试 composite path 表达式索引，同时不会与 JSONB 查询含义冲突。

---

## 12. 生成实现方案

推荐先用纯 SQL 生成，避免外部依赖。核心结构：

```sql
\set row_count 1000000
\set seed 0.42

SELECT setseed(:seed);

TRUNCATE TABLE materials_bench_v3 RESTART IDENTITY;

WITH params AS (
    SELECT :row_count::BIGINT AS n
),
base AS (
    SELECT
        gs,
        random() AS r_class,
        random() AS r_variant,
        random() AS r_dopant,
        random() AS r_phase,
        random() AS r_method,
        random() AS r_noise
    FROM generate_series(1, (SELECT n FROM params)) AS gs
),
classed AS (
    SELECT
        *,
        CASE
            WHEN r_class < 0.28 THEN '钙钛矿氧化物'
            WHEN r_class < 0.46 THEN '高熵合金'
            WHEN r_class < 0.60 THEN '拓扑材料'
            WHEN r_class < 0.70 THEN '二维半导体'
            WHEN r_class < 0.79 THEN '热电材料'
            WHEN r_class < 0.87 THEN '镍基氧化物电子相变材料'
            WHEN r_class < 0.92 THEN '锰基磷化物'
            WHEN r_class < 0.96 THEN '锰基硫化物'
            WHEN r_class < 0.99 THEN '红外伪装材料'
            ELSE '稀土掺杂氧化物'
        END AS material_class
    FROM base
),
features AS (
    -- 按 material_class 派生 chemical_formula、elements、crystal_system、物性字段
),
assembled AS (
    -- 构造 range、JSONB、composite 字段
)
INSERT INTO materials_bench_v3 (...)
SELECT ...
FROM assembled;

ANALYZE materials_bench_v3;
```

如果 SQL 生成逻辑变得过长，也可以转为 Python streaming COPY：

```text
Python generator -> CSV/STDIN -> COPY materials_bench_v3 FROM STDIN
```

但第一版建议用 SQL，便于复现和分发。

---

## 13. 选择率验证需求

必须额外提供 `materials_bench_validate_v3.sql`，每次生成后检查选择率。

### 13.1 基础分布验证

```sql
SELECT COUNT(*) FROM materials_bench_v3;

SELECT material_class,
       COUNT(*) AS cnt,
       ROUND(COUNT(*) * 100.0 / SUM(COUNT(*)) OVER (), 3) AS pct
FROM materials_bench_v3
GROUP BY material_class
ORDER BY cnt DESC;
```

### 13.2 workload 选择率验证

至少覆盖：

```sql
SELECT
  COUNT(*) FILTER (WHERE chemical_formula LIKE 'MnS-%') AS q3_rows,
  COUNT(*) FILTER (WHERE structure_temperature BETWEEN 290 AND 310) AS q4_rows,
  COUNT(*) FILTER (WHERE tmit_k > 250) AS q5_rows,
  COUNT(*) FILTER (WHERE elements @> ARRAY['Mn']::TEXT[]) AS q9_rows,
  COUNT(*) FILTER (WHERE dopants @> ARRAY['La']::TEXT[]) AS q11_rows,
  COUNT(*) FILTER (WHERE properties @> '{"experiment": {"sample_batch": "batch_0042"}}'::JSONB) AS q17_rows,
  COUNT(*) FILTER (WHERE temp_range @> 300::NUMERIC) AS q22_rows,
  COUNT(*) FILTER (WHERE pressure_range && numrange(20, 50, '[)')) AS q23_rows,
  COUNT(*) FILTER (WHERE wavelength_range && numrange(8, 14, '[)')) AS q25_rows
FROM materials_bench_v3;
```

验证输出应同时给出百分比。后续如果某个查询选择率偏高/偏低，应优先调整数据生成参数，而不是随意改 workload。

---

## 14. 与 workload 的对应关系

| workload 组 | 数据生成必须保证 |
|---|---|
| Q1-Q8 B-Tree | 标量字段有不同基数与选择率，`density/tmit_k` 支持 Top-K |
| Q9-Q15 GIN array | 多个数组字段存在，且选择率从低到高分层 |
| Q16-Q20 GIN JSONB | `properties` 为嵌套 JSONB，且部分 key 稀疏 |
| Q21-Q25 GiST range | 三个 range 字段都有可控重叠/包含选择率 |
| Q26-Q29 BRIN | 时间字段与物理顺序有相关性 |
| Q30-Q34 组合查询 | 字段间相关性不能被独立随机破坏 |
| Q35-Q36 composite | 复合类型字段与拉平字段/JSONB 字段保持一致 |

---

## 15. 实施顺序

建议按以下顺序推进：

1. 写 `materials_bench_data_v3.sql`，先支持 `100K`。
2. 写 `materials_bench_validate_v3.sql`，校验类别分布和 36 条 workload 选择率。
3. 根据 `100K` 结果调整分布参数。
4. 扩到 `1M`，再次校验选择率和 planner 行为。
5. 固定参数后生成 `10M`，跑正式实验。
6. 如果 `Oracle-Full` 索引过多，再从 `full` 裁剪出 `Oracle-Budgeted`。

---

## 16. 最终判定标准

一个合格的 `materials_bench_v3` 数据生成版本应满足：

1. `100K / 1M / 10M` 分布趋势一致；
2. 类别、元素、物性、JSONB、range 字段之间有材料语义相关性；
3. 每类索引至少有 2-3 条查询能稳定体现收益；
4. 每类索引也保留 1 条高选择率查询，允许 Seq Scan 合理胜出；
5. `BRIN(created_at)` 明显受益于物理相关性；
6. `updated_at` 可作为弱相关 BRIN 对照；
7. 复合类型路径查询能测试 expression index 和 advisor path extraction；
8. 所有 workload 常量都能在数据中稳定命中，不能出现意外 0 行。
