-- materials_bench_v3 选择率校验脚本 (plan §13)
-- 用法：psql -d materials_bench -f materials_bench_validate_v3.sql
-- 生成数据后执行，检查类别分布和 36 条 workload 的选择率是否命中目标区间。

\pset pager off
\pset format aligned

-- ============================================================
-- 1. 总行数
-- ============================================================
\echo '========== 1. 总行数 =========='
SELECT count(*) AS total_rows FROM materials_bench_v3;

-- ============================================================
-- 2. material_class 分布 (plan §4 Zipf-like)
-- ============================================================
\echo ''
\echo '========== 2. material_class 分布 =========='
SELECT material_class,
       count(*) AS cnt,
       round(count(*) * 100.0 / sum(count(*)) OVER (), 2) AS pct,
       CASE material_class
         WHEN '钙钛矿氧化物' THEN '28%'
         WHEN '高熵合金' THEN '18%'
         WHEN '拓扑材料' THEN '14%'
         WHEN '二维半导体' THEN '10%'
         WHEN '热电材料' THEN '9%'
         WHEN '镍基氧化物电子相变材料' THEN '8%'
         WHEN '锰基磷化物' THEN '5%'
         WHEN '锰基硫化物' THEN '4%'
         WHEN '红外伪装材料' THEN '3%'
         WHEN '稀土掺杂氧化物' THEN '1%'
       END AS target
FROM materials_bench_v3
GROUP BY material_class
ORDER BY cnt DESC;

-- ============================================================
-- 3. 关键字段非空率 (plan §7.1)
-- ============================================================
\echo ''
\echo '========== 3. 关键字段非空率 =========='
SELECT
  round(count(*) * 100.0 / sum(count(*)) OVER (), 1) AS pct_of_total,
  count(density)              AS density_nn,
  count(band_gap_ev)          AS band_gap_nn,
  count(formation_energy)     AS formation_energy_nn,
  count(tmit_k)               AS tmit_k_nn,
  count(curie_temp_k)         AS curie_temp_k_nn,
  count(neel_temp_k)          AS neel_temp_k_nn,
  count(seebeck_peak)         AS seebeck_peak_nn,
  count(resistivity_300k)     AS resistivity_nn,
  count(emissivity_8_14um)    AS emissivity_nn,
  count(structure_temperature) AS struct_temp_nn,
  count(structure_pressure)   AS struct_pressure_nn
FROM materials_bench_v3;

SELECT
  'density(100%)'              AS field, round(count(density)*100.0/(SELECT count(*) FROM materials_bench_v3),1) AS pct FROM materials_bench_v3
UNION ALL SELECT 'band_gap(70-90%)',     round(count(band_gap_ev)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'formation_energy(80-100%)', round(count(formation_energy)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'tmit_k(10-18%)',       round(count(tmit_k)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'curie_temp(10-20%)',   round(count(curie_temp_k)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'neel_temp(8-15%)',     round(count(neel_temp_k)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'seebeck(8-15%)',       round(count(seebeck_peak)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'resistivity(60-90%)',  round(count(resistivity_300k)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'emissivity(8-12%)',    round(count(emissivity_8_14um)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3
UNION ALL SELECT 'struct_temp',          round(count(structure_temperature)*100.0/(SELECT count(*) FROM materials_bench_v3),1) FROM materials_bench_v3;

-- ============================================================
-- 4. B-Tree workload 选择率 (Q1-Q8)
-- ============================================================
\echo ''
\echo '========== 4. B-Tree workload 选择率 (Q1-Q8) =========='
SELECT
  count(*) AS total,
  count(*) FILTER (WHERE material_id = 50000)                           AS q1_rows,
  count(*) FILTER (WHERE material_class = '镍基氧化物电子相变材料')       AS q2_rows,
  count(*) FILTER (WHERE chemical_formula LIKE 'MnS-%')                AS q3_rows,
  count(*) FILTER (WHERE structure_temperature BETWEEN 290 AND 310)     AS q4_rows,
  count(*) FILTER (WHERE tmit_k > 250)                                  AS q5_rows,
  count(*) FILTER (WHERE curie_temp_k BETWEEN 250 AND 330)             AS q7_rows,
  count(*) FILTER (WHERE band_gap_ev BETWEEN 1.2 AND 1.8)              AS q8_rows
FROM materials_bench_v3;

SELECT 'Q1 material_id=50000'      AS query, count(*) AS rows, round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) AS pct FROM materials_bench_v3 WHERE material_id = 50000
UNION ALL SELECT 'Q2 镍基氧化物',    count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE material_class = '镍基氧化物电子相变材料'
UNION ALL SELECT 'Q3 MnS-% (prefix)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE chemical_formula LIKE 'MnS-%'
UNION ALL SELECT 'Q4 struct_temp 290-310 (1-5%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE structure_temperature BETWEEN 290 AND 310
UNION ALL SELECT 'Q5 tmit_k>250 (3-8%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE tmit_k > 250
UNION ALL SELECT 'Q7 curie 250-330 (2-6%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE curie_temp_k BETWEEN 250 AND 330
UNION ALL SELECT 'Q8 band_gap 1.2-1.8 (3-8%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE band_gap_ev BETWEEN 1.2 AND 1.8;

-- ============================================================
-- 5. GIN array workload 选择率 (Q9-Q15)
-- ============================================================
\echo ''
\echo '========== 5. GIN array workload 选择率 (Q9-Q15) =========='
SELECT 'Q9 elements @> [Mn]'        AS query, count(*) AS rows, round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) AS pct FROM materials_bench_v3 WHERE elements @> ARRAY['Mn']::TEXT[]
UNION ALL SELECT 'Q10 elements @> [Ni,O]', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE elements @> ARRAY['Ni','O']::TEXT[]
UNION ALL SELECT 'Q11 dopants @> [La] (1-1.5%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE dopants @> ARRAY['La']::TEXT[]
UNION ALL SELECT 'Q12 dopants && [Sr,Ca,Ba] (10-20%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE dopants && ARRAY['Sr','Ca','Ba']::TEXT[]
UNION ALL SELECT 'Q13 phases && [peri,spin] (25-40%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE phases && ARRAY['perovskite','spinel']::TEXT[]
UNION ALL SELECT 'Q14 methods @> [four_probe] (5-10%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE measurement_methods @> ARRAY['four_probe']::TEXT[]
UNION ALL SELECT 'Q15 cif && [ICSD_42] (0.1-0.5%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE cif_files && ARRAY['ICSD_000042.cif']::TEXT[];

-- ============================================================
-- 6. GIN JSONB workload 选择率 (Q16-Q20)
-- ============================================================
\echo ''
\echo '========== 6. GIN JSONB workload 选择率 (Q16-Q20) =========='
SELECT 'Q16 orthorhombic (10-20%)' AS query, count(*) AS rows, round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) AS pct
  FROM materials_bench_v3 WHERE properties @> '{"structure": {"crystal_system": "orthorhombic"}}'::JSONB
UNION ALL SELECT 'Q17 batch_0042 (0.1-0.3%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE properties @> '{"experiment": {"sample_batch": "batch_0042"}}'::JSONB
UNION ALL SELECT 'Q18 Mott transition (3-8%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE properties @> '{"electrical": {"phase_transition_mech": "Mott transition"}}'::JSONB
UNION ALL SELECT 'Q19 JSONPath tmit>250 (3-8%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE properties @? '$.electrical.tmit_k ? (@ > 250)'
UNION ALL SELECT 'Q20 JSONPath emiss>0.7 (1-3%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE properties @? '$.optical.emissivity_8_14um ? (@ > 0.7)';

-- ============================================================
-- 7. GiST range workload 选择率 (Q21-Q25)
-- ============================================================
\echo ''
\echo '========== 7. GiST range workload 选择率 (Q21-Q25) =========='
SELECT 'Q21 temp&&[250,420) (5-10%)' AS query, count(*) AS rows, round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) AS pct FROM materials_bench_v3 WHERE temp_range && numrange(250, 420, '[)')
UNION ALL SELECT 'Q22 temp@>300 (2-5%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE temp_range @> 300::NUMERIC
UNION ALL SELECT 'Q23 pres&&[20,50) (1-3%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE pressure_range && numrange(20, 50, '[)')
UNION ALL SELECT 'Q24 pres@>2.5 (5-10%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE pressure_range @> 2.5::NUMERIC
UNION ALL SELECT 'Q25 wl&&[8,14) (3-8%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) FROM materials_bench_v3 WHERE wavelength_range && numrange(8, 14, '[)');

-- ============================================================
-- 8. BRIN 时间 workload 选择率 (Q26-Q29)
-- ============================================================
\echo ''
\echo '========== 8. BRIN 时间 workload 选择率 (Q26-Q29) =========='
SELECT 'Q26 created 2021-01' AS query, count(*) AS rows, round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) AS pct
  FROM materials_bench_v3 WHERE created_at >= TIMESTAMP '2021-01-01' AND created_at < TIMESTAMP '2021-02-01'
UNION ALL SELECT 'Q27 updated 2021-06', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE updated_at >= TIMESTAMP '2021-06-01' AND updated_at < TIMESTAMP '2021-07-01'
UNION ALL SELECT 'Q28 created 2021-06 agg', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE created_at >= TIMESTAMP '2021-06-01' AND created_at < TIMESTAMP '2021-07-01'
UNION ALL SELECT 'Q29 created 2021-03..06 + 热电', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE created_at >= TIMESTAMP '2021-03-01' AND created_at < TIMESTAMP '2021-06-01' AND material_class = '热电材料';

-- ============================================================
-- 9. 组合查询选择率 (Q30-Q34)
-- ============================================================
\echo ''
\echo '========== 9. 组合查询选择率 (Q30-Q34) =========='
SELECT 'Q30 镍基+Ni,O+tmit 250-380' AS query, count(*) AS rows, round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),4) AS pct
  FROM materials_bench_v3 WHERE material_class = '镍基氧化物电子相变材料' AND elements @> ARRAY['Ni','O']::TEXT[] AND tmit_k BETWEEN 250 AND 380
UNION ALL SELECT 'Q31 ortho+temp&&[250,420)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),4)
  FROM materials_bench_v3 WHERE properties @> '{"structure": {"crystal_system": "orthorhombic"}}'::JSONB AND temp_range && numrange(250, 420, '[)')
UNION ALL SELECT 'Q32 La+pres&&[5,20)+band 1-2.5', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),4)
  FROM materials_bench_v3 WHERE dopants @> ARRAY['La']::TEXT[] AND pressure_range && numrange(5, 20, '[)') AND band_gap_ev BETWEEN 1.0 AND 2.5
UNION ALL SELECT 'Q33 perov+xrd+created 2020-21', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),4)
  FROM materials_bench_v3 WHERE phases && ARRAY['perovskite']::TEXT[] AND properties @> '{"experiment": {"measurement_method": "xrd"}}'::JSONB AND created_at >= TIMESTAMP '2020-06-01' AND created_at < TIMESTAMP '2021-06-01'
UNION ALL SELECT 'Q34 镍基+Ni,O+four_probe+temp+created', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),4)
  FROM materials_bench_v3 WHERE material_class = '镍基氧化物电子相变材料' AND elements @> ARRAY['Ni','O']::TEXT[] AND properties @> '{"experiment": {"measurement_method": "four_probe"}}'::JSONB AND temp_range && numrange(250, 500, '[)') AND created_at >= TIMESTAMP '2020-06-01' AND created_at < TIMESTAMP '2021-06-01';

-- ============================================================
-- 10. 复合类型表达式选择率 (Q35-Q36)
-- ============================================================
\echo ''
\echo '========== 10. 复合类型表达式选择率 (Q35-Q36) =========='
SELECT 'Q35 (basic_info).formula LIKE Mn%' AS query, count(*) AS rows, round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3) AS pct
  FROM materials_bench_v3 WHERE (basic_info).chemical_formula LIKE 'Mn%'
UNION ALL SELECT 'Q36 (exp_info).batch=batch_0042 (0.1-0.3%)', count(*), round(count(*)*100.0/(SELECT count(*) FROM materials_bench_v3),3)
  FROM materials_bench_v3 WHERE (experiment_info).sample_batch = 'batch_0042';

-- ============================================================
-- 11. 一致性校验：复合类型 vs 拉平字段 vs JSONB
-- ============================================================
\echo ''
\echo '========== 11. 一致性校验（应为 0）=========='
SELECT 'basic_info.chemical_formula != chemical_formula' AS check, count(*) AS mismatches
  FROM materials_bench_v3 WHERE (basic_info).chemical_formula <> chemical_formula
UNION ALL SELECT 'experiment_info.sample_batch != JSONB sample_batch', count(*)
  FROM materials_bench_v3 WHERE (experiment_info).sample_batch <> properties->'experiment'->>'sample_batch'
UNION ALL SELECT 'experiment_info.measurement_method != JSONB', count(*)
  FROM materials_bench_v3 WHERE (experiment_info).measurement_method <> properties->'experiment'->>'measurement_method'
UNION ALL SELECT 'basic_info.experimental_result != experimental_result', count(*)
  FROM materials_bench_v3 WHERE (basic_info).experimental_result <> experimental_result;

-- ============================================================
-- 12. 数组字段统计
-- ============================================================
\echo ''
\echo '========== 12. 数组字段统计 =========='
SELECT
  round(avg(array_length(dopants, 1))::NUMERIC, 3)              AS avg_dopants_len,
  round(avg(array_length(phases, 1))::NUMERIC, 3)               AS avg_phases_len,
  round(avg(array_length(measurement_methods, 1))::NUMERIC, 3)  AS avg_methods_len,
  round(avg(array_length(cif_files, 1))::NUMERIC, 3)            AS avg_cif_len,
  count(*) FILTER (WHERE dopants = '{}')                        AS empty_dopants,
  round(count(*) FILTER (WHERE dopants = '{}') * 100.0 / count(*), 1) AS empty_dopants_pct
FROM materials_bench_v3;

-- ============================================================
-- 13. 时间字段范围与 BRIN 相关性
-- ============================================================
\echo ''
\echo '========== 13. 时间字段范围 =========='
SELECT min(created_at) AS min_created, max(created_at) AS max_created,
       min(updated_at) AS min_updated, max(updated_at) AS max_updated
FROM materials_bench_v3;

-- correlation 接近 1 表示与物理顺序强相关（BRIN 友好），接近 0 表示弱相关
SELECT
  round(correlation, 4) AS created_at_corr,
  'BRIN(created_at) 应高效' AS note
FROM pg_stats WHERE tablename = 'materials_bench_v3' AND attname = 'created_at'
UNION ALL
SELECT
  round(correlation, 4),
  'BRIN(updated_at) 弱相关对照'
FROM pg_stats WHERE tablename = 'materials_bench_v3' AND attname = 'updated_at';

\echo ''
\echo '========== 校验完成 =========='
