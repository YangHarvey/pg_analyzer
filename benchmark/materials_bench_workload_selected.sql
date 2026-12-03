-- materials_bench_v3 测试查询集合（22 条）
-- 筛选口径：自适应索引构建算法生成索引后，10,000,000 行数据上中位响应时间低于 1 秒的查询。
-- 测量方式：1 次预热 + 3 次正式执行，取中位数。

-- Q1: material_id 点查（标量，参考响应时间 0.1 ms）
SELECT *
FROM materials_bench_v3
WHERE material_id = 50000;

-- Q2: 化学式前缀匹配（标量，参考响应时间 431.3 ms）
SELECT material_id, material_class, chemical_formula
FROM materials_bench_v3
WHERE chemical_formula LIKE 'MnS-%';

-- Q3: 晶体结构测量温度范围（标量，参考响应时间 261.3 ms）
SELECT material_id, chemical_formula, structure_temperature, space_group
FROM materials_bench_v3
WHERE structure_temperature BETWEEN 290 AND 310;

-- Q4: 金属-绝缘体转变温度 Top-K（标量，参考响应时间 0.2 ms）
SELECT material_id, material_class, chemical_formula, tmit_k
FROM materials_bench_v3
WHERE tmit_k > 250
ORDER BY tmit_k DESC
LIMIT 50;

-- Q5: 密度 Top-K（标量，参考响应时间 0.5 ms）
SELECT material_id, material_class, chemical_formula, density
FROM materials_bench_v3
ORDER BY density DESC
LIMIT 100;

-- Q6: 居里温度范围过滤（标量，参考响应时间 479.1 ms）
SELECT material_id, material_class, chemical_formula, curie_temp_k
FROM materials_bench_v3
WHERE curie_temp_k BETWEEN 250 AND 330;

-- Q7: 稀疏掺杂元素包含（数组，参考响应时间 221.5 ms）
SELECT material_id, chemical_formula, dopants
FROM materials_bench_v3
WHERE dopants @> ARRAY['La']::TEXT[];

-- Q8: CIF 文件集合重叠（数组，参考响应时间 93.8 ms）
SELECT material_id, chemical_formula, cif_files
FROM materials_bench_v3
WHERE cif_files && ARRAY['ICSD_000042.cif']::TEXT[];

-- Q9: JSONB 实验批次过滤（JSONB 嵌套，参考响应时间 40.2 ms）
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @> '{"experiment": {"sample_batch": "batch_0042"}}'::JSONB;

-- Q10: JSONB 电输运机理过滤（JSONB 嵌套，参考响应时间 453.7 ms）
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @> '{"electrical": {"phase_transition_mech": "Mott transition"}}'::JSONB;

-- Q11: JSONPath 光学属性过滤（JSONB 嵌套，参考响应时间 844.5 ms）
SELECT material_id, chemical_formula, properties
FROM materials_bench_v3
WHERE properties @? '$.optical.emissivity_8_14um ? (@ > 0.7)';

-- Q12: 温度区间包含点（区间，参考响应时间 454.9 ms）
SELECT material_id, chemical_formula, temp_range
FROM materials_bench_v3
WHERE temp_range @> 300::NUMERIC;

-- Q13: 高压区间重叠（区间，参考响应时间 577.6 ms）
SELECT material_id, chemical_formula, pressure_range
FROM materials_bench_v3
WHERE pressure_range && numrange(20, 50, '[)');

-- Q14: 红外波段区间重叠（区间，参考响应时间 443.8 ms）
SELECT material_id, chemical_formula, wavelength_range
FROM materials_bench_v3
WHERE wavelength_range && numrange(8, 14, '[)');

-- Q15: created_at 月级范围（时间，参考响应时间 103.4 ms）
SELECT material_id, chemical_formula, created_at
FROM materials_bench_v3
WHERE created_at >= TIMESTAMP '2021-01-01 00:00:00'
  AND created_at < TIMESTAMP '2021-02-01 00:00:00';

-- Q16: updated_at 月级范围（时间，参考响应时间 312.1 ms）
SELECT material_id, chemical_formula, updated_at
FROM materials_bench_v3
WHERE updated_at >= TIMESTAMP '2021-06-01 00:00:00'
  AND updated_at < TIMESTAMP '2021-07-01 00:00:00';

-- Q17: created_at 时间窗口聚合（时间，参考响应时间 52.6 ms）
SELECT date_trunc('day', created_at) AS created_day, COUNT(*) AS material_count
FROM materials_bench_v3
WHERE created_at >= TIMESTAMP '2021-06-01 00:00:00'
  AND created_at < TIMESTAMP '2021-07-01 00:00:00'
GROUP BY created_day
ORDER BY created_day;

-- Q18: 时间范围 + 类别聚合（时间，参考响应时间 32.6 ms）
SELECT material_class, COUNT(*) AS material_count
FROM materials_bench_v3
WHERE created_at >= TIMESTAMP '2021-03-01 00:00:00'
  AND created_at < TIMESTAMP '2021-06-01 00:00:00'
  AND material_class = '热电材料'
GROUP BY material_class;

-- Q19: 类别 + 数组 + 标量范围（多条件组合，参考响应时间 987.9 ms）
SELECT material_id, material_class, chemical_formula, elements, tmit_k
FROM materials_bench_v3
WHERE material_class = '镍基氧化物电子相变材料'
  AND elements @> ARRAY['Ni', 'O']::TEXT[]
  AND tmit_k BETWEEN 250 AND 380;

-- Q20: 掺杂 + 压力区间 + 带隙（多条件组合，参考响应时间 516.0 ms）
SELECT material_id, chemical_formula, dopants, pressure_range, band_gap_ev
FROM materials_bench_v3
WHERE dopants @> ARRAY['La']::TEXT[]
  AND pressure_range && numrange(5, 20, '[)')
  AND band_gap_ev BETWEEN 1.0 AND 2.5;

-- Q21: 复合类型 chemical_formula 前缀匹配（复合类型嵌套，参考响应时间 644.9 ms）
SELECT material_id, (basic_info).chemical_formula AS formula, material_class
FROM materials_bench_v3
WHERE (basic_info).chemical_formula LIKE 'Mn%';

-- Q22: 复合类型 sample_batch 等值过滤（复合类型嵌套，参考响应时间 42.2 ms）
SELECT material_id, chemical_formula, (experiment_info).sample_batch AS sample_batch
FROM materials_bench_v3
WHERE (experiment_info).sample_batch = 'batch_0042';
