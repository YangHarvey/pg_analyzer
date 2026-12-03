-- materials_bench_v3 workload
-- 说明：保留纯 SELECT，便于 Dexter / SWIRL / HypoPG / EXPLAIN ANALYZE / 手工索引评估复用。
-- 覆盖：B-Tree、GIN array、GIN JSONB、GiST range、BRIN time、异构组合、复合类型表达式索引。

-- ============================================================
-- A. B-Tree 标量访问模式
-- ============================================================

-- Q1: material_id 点查，预期 B-Tree(material_id)
SELECT *
FROM materials_bench_v3
WHERE material_id = 50000;

-- Q2: 材料类别等值过滤，预期 B-Tree(material_class)
SELECT material_id, material_class, chemical_formula, density
FROM materials_bench_v3
WHERE material_class = '镍基氧化物电子相变材料';

-- Q3: 化学式前缀匹配，预期 B-Tree(chemical_formula text_pattern_ops)
SELECT material_id, material_class, chemical_formula
FROM materials_bench_v3
WHERE chemical_formula LIKE 'MnS-%';

-- Q4: 晶体结构测量温度范围，预期 B-Tree(structure_temperature)
SELECT material_id, chemical_formula, structure_temperature, space_group
FROM materials_bench_v3
WHERE structure_temperature BETWEEN 290 AND 310;

-- Q5: 金属-绝缘体转变温度 Top-K，预期 B-Tree(tmit_k DESC)
SELECT material_id, material_class, chemical_formula, tmit_k
FROM materials_bench_v3
WHERE tmit_k > 250
ORDER BY tmit_k DESC
LIMIT 50;

-- Q6: 密度 Top-K，预期 B-Tree(density DESC)
SELECT material_id, material_class, chemical_formula, density
FROM materials_bench_v3
ORDER BY density DESC
LIMIT 100;

-- Q7: 居里温度范围过滤，预期 B-Tree(curie_temp_k)
SELECT material_id, material_class, chemical_formula, curie_temp_k
FROM materials_bench_v3
WHERE curie_temp_k BETWEEN 250 AND 330;

-- Q8: 带隙范围过滤，预期 B-Tree(band_gap_ev)
SELECT material_id, material_class, chemical_formula, band_gap_ev
FROM materials_bench_v3
WHERE band_gap_ev BETWEEN 1.2 AND 1.8;

-- ============================================================
-- B. GIN 数组访问模式
-- ============================================================

-- Q9: 元素数组单元素包含，预期 GIN(elements)
SELECT material_id, chemical_formula, elements
FROM materials_bench_v3
WHERE elements @> ARRAY['Mn']::TEXT[];

-- Q10: 元素数组多元素包含，预期 GIN(elements)
SELECT material_id, chemical_formula, elements
FROM materials_bench_v3
WHERE elements @> ARRAY['Ni', 'O']::TEXT[];

-- Q11: 稀疏掺杂元素包含，预期 GIN(dopants)
SELECT material_id, chemical_formula, dopants
FROM materials_bench_v3
WHERE dopants @> ARRAY['La']::TEXT[];

-- Q12: 掺杂元素重叠，预期 GIN(dopants)
SELECT material_id, chemical_formula, dopants
FROM materials_bench_v3
WHERE dopants && ARRAY['Sr', 'Ca', 'Ba']::TEXT[];

-- Q13: 材料相组成重叠，预期 GIN(phases)
SELECT material_id, material_class, chemical_formula, phases
FROM materials_bench_v3
WHERE phases && ARRAY['perovskite', 'spinel']::TEXT[];

-- Q14: 测量方法包含，预期 GIN(measurement_methods)
SELECT material_id, chemical_formula, measurement_methods
FROM materials_bench_v3
WHERE measurement_methods @> ARRAY['four_probe']::TEXT[];

-- Q15: CIF 文件集合重叠，预期 GIN(cif_files)
SELECT material_id, chemical_formula, cif_files
FROM materials_bench_v3
WHERE cif_files && ARRAY['ICSD_000042.cif']::TEXT[];

-- ============================================================
-- C. GIN JSONB 访问模式
-- ============================================================

-- Q16: JSONB 嵌套结构 containment，预期 GIN(properties jsonb_path_ops)
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @> '{"structure": {"crystal_system": "orthorhombic"}}'::JSONB;

-- Q17: JSONB 实验批次过滤，预期 GIN(properties jsonb_path_ops)
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @> '{"experiment": {"sample_batch": "batch_0042"}}'::JSONB;

-- Q18: JSONB 电输运机理过滤，预期 GIN(properties)
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @> '{"electrical": {"phase_transition_mech": "Mott transition"}}'::JSONB;

-- Q19: JSONPath 数值过滤，预期 GIN(properties)
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @? '$.electrical.tmit_k ? (@ > 250)';

-- Q20: JSONPath 光学属性过滤，预期 GIN(properties)
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @? '$.optical.emissivity_8_14um ? (@ > 0.7)';

-- ============================================================
-- D. GiST range 访问模式
-- ============================================================

-- Q21: 温度区间重叠，预期 GiST(temp_range)
SELECT material_id, chemical_formula, temp_range
FROM materials_bench_v3
WHERE temp_range && numrange(250, 420, '[)');

-- Q22: 温度区间包含点，预期 GiST(temp_range)
SELECT material_id, chemical_formula, temp_range
FROM materials_bench_v3
WHERE temp_range @> 300::NUMERIC;

-- Q23: 高压区间重叠，预期 GiST(pressure_range)
SELECT material_id, chemical_formula, pressure_range
FROM materials_bench_v3
WHERE pressure_range && numrange(20, 50, '[)');

-- Q24: 压力区间包含点，预期 GiST(pressure_range)
SELECT material_id, chemical_formula, pressure_range
FROM materials_bench_v3
WHERE pressure_range @> 2.5::NUMERIC;

-- Q25: 红外波段区间重叠，预期 GiST(wavelength_range)
SELECT material_id, chemical_formula, wavelength_range
FROM materials_bench_v3
WHERE wavelength_range && numrange(8, 14, '[)');

-- ============================================================
-- E. BRIN 时间访问模式
-- ============================================================

-- Q26: created_at 月级范围，预期 BRIN(created_at)
SELECT material_id, chemical_formula, created_at
FROM materials_bench_v3
WHERE created_at >= TIMESTAMP '2021-01-01 00:00:00'
  AND created_at < TIMESTAMP '2021-02-01 00:00:00';

-- Q27: updated_at 月级范围，预期 BRIN(updated_at)
SELECT material_id, chemical_formula, updated_at
FROM materials_bench_v3
WHERE updated_at >= TIMESTAMP '2021-06-01 00:00:00'
  AND updated_at < TIMESTAMP '2021-07-01 00:00:00';

-- Q28: created_at 时间窗口聚合，预期 BRIN(created_at)
SELECT date_trunc('day', created_at) AS created_day, COUNT(*) AS material_count
FROM materials_bench_v3
WHERE created_at >= TIMESTAMP '2021-06-01 00:00:00'
  AND created_at < TIMESTAMP '2021-07-01 00:00:00'
GROUP BY created_day
ORDER BY created_day;

-- Q29: 时间范围 + 类别聚合，预期 BRIN(created_at) + B-Tree(material_class)
SELECT material_class, COUNT(*) AS material_count
FROM materials_bench_v3
WHERE created_at >= TIMESTAMP '2021-03-01 00:00:00'
  AND created_at < TIMESTAMP '2021-06-01 00:00:00'
  AND material_class = '热电材料'
GROUP BY material_class;

-- ============================================================
-- F. 多条件异构组合查询
-- ============================================================

-- Q30: 类别 + 数组 + 标量范围，预期 B-Tree + GIN + B-Tree
SELECT material_id, material_class, chemical_formula, elements, tmit_k
FROM materials_bench_v3
WHERE material_class = '镍基氧化物电子相变材料'
  AND elements @> ARRAY['Ni', 'O']::TEXT[]
  AND tmit_k BETWEEN 250 AND 380;

-- Q31: JSONB + 温度区间，预期 GIN + GiST
SELECT material_id, chemical_formula, properties, temp_range
FROM materials_bench_v3
WHERE properties @> '{"structure": {"crystal_system": "orthorhombic"}}'::JSONB
  AND temp_range && numrange(250, 420, '[)');

-- Q32: 掺杂 + 压力区间 + 带隙，预期 GIN + GiST + B-Tree
SELECT material_id, chemical_formula, dopants, pressure_range, band_gap_ev
FROM materials_bench_v3
WHERE dopants @> ARRAY['La']::TEXT[]
  AND pressure_range && numrange(5, 20, '[)')
  AND band_gap_ev BETWEEN 1.0 AND 2.5;

-- Q33: 相组成 + JSONB 实验方法 + 时间范围，预期 GIN + GIN + BRIN
SELECT material_id, material_class, chemical_formula, phases, created_at
FROM materials_bench_v3
WHERE phases && ARRAY['perovskite']::TEXT[]
  AND properties @> '{"experiment": {"measurement_method": "xrd"}}'::JSONB
  AND created_at >= TIMESTAMP '2020-06-01 00:00:00'
  AND created_at < TIMESTAMP '2021-06-01 00:00:00';

-- Q34: 综合科学分析查询，预期异构组合 + Top-K
SELECT material_id, material_class, chemical_formula, density, elements, properties, temp_range, created_at
FROM materials_bench_v3
WHERE material_class = '镍基氧化物电子相变材料'
  AND elements @> ARRAY['Ni', 'O']::TEXT[]
  AND properties @> '{"experiment": {"measurement_method": "four_probe"}}'::JSONB
  AND temp_range && numrange(250, 500, '[)')
  AND created_at >= TIMESTAMP '2020-06-01 00:00:00'
  AND created_at < TIMESTAMP '2021-06-01 00:00:00'
ORDER BY density DESC
LIMIT 100;

-- ============================================================
-- G. 复合类型表达式访问模式
-- ============================================================

-- Q35: 复合类型 chemical_formula 前缀匹配，预期表达式索引 ((basic_info).chemical_formula text_pattern_ops)
SELECT material_id, (basic_info).chemical_formula AS formula, material_class
FROM materials_bench_v3
WHERE (basic_info).chemical_formula LIKE 'Mn%';

-- Q36: 复合类型 sample_batch 等值过滤，预期表达式索引 ((experiment_info).sample_batch)
SELECT material_id, chemical_formula, (experiment_info).sample_batch AS sample_batch
FROM materials_bench_v3
WHERE (experiment_info).sample_batch = 'batch_0042';
