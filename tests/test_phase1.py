"""Phase 1 单元测试（纯逻辑，无需数据库）。

覆盖：
  1. pglast AST 谓词/排序/连接/函数/复合类型/JSONB 提取
  2. 11 条映射规则与一谓词多候选 + what-if 能力矩阵标注
  3. 四要素语义适用性剪枝与稀疏相关性矩阵 A(i, q)
  4. PendingProxyEstimator 分流接口
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pg_advisor.candidate_gen import CandidateGenerator
from pg_advisor.extractor import extract_predicates, extract_tables_from_sql
from pg_advisor.models import ColumnStats, TableStats, WorkloadQuery
from pg_advisor.relevance import build_relevance_matrix, is_candidate_applicable
from pg_advisor.whatif import PendingProxyEstimator


def _mock_catalog():
    """构造贴近 materials_bench_v3 + 多表场景的模拟目录统计。"""
    mat = TableStats(
        table_name="materials_bench_v3",
        relpages=1_112_359,
        reltuples=10_000_000,
        heap_bytes=9_000_000_000,
        columns={
            "material_id": ColumnStats("materials_bench_v3", "material_id", "bigint", "integer", correlation=1.0),
            "material_class": ColumnStats("materials_bench_v3", "material_class", "text", "text", correlation=0.15),
            "chemical_formula": ColumnStats("materials_bench_v3", "chemical_formula", "text", "text", correlation=0.1),
            "tmit_k": ColumnStats("materials_bench_v3", "tmit_k", "numeric(8,2)", "numeric", null_frac=0.90, correlation=0.0),
            "density": ColumnStats("materials_bench_v3", "density", "numeric(8,3)", "numeric", null_frac=0.0, correlation=0.0),
            "elements": ColumnStats("materials_bench_v3", "elements", "text[]", "text", is_array=True),
            "dopants": ColumnStats("materials_bench_v3", "dopants", "text[]", "text", is_array=True),
            "properties": ColumnStats("materials_bench_v3", "properties", "jsonb", "jsonb", is_jsonb=True),
            "temp_range": ColumnStats("materials_bench_v3", "temp_range", "numrange", "numrange", is_range=True),
            "created_at": ColumnStats("materials_bench_v3", "created_at", "timestamp without time zone", "timestamp", correlation=1.0),
            "basic_info": ColumnStats(
                "materials_bench_v3", "basic_info", "bench_basic_info", "bench_basic_info",
                is_composite=True, subfields={"chemical_formula": "text"},
            ),
            "experiment_info": ColumnStats(
                "materials_bench_v3", "experiment_info", "bench_experiment_info", "bench_experiment_info",
                is_composite=True, subfields={"sample_batch": "text"},
            ),
        },
    )
    users = TableStats(
        table_name="users",
        relpages=500,
        reltuples=50_000,
        heap_bytes=4_000_000,
        columns={
            "id": ColumnStats("users", "id", "bigint", "integer"),
            "name": ColumnStats("users", "name", "text", "text"),
            "bio": ColumnStats("users", "bio", "text", "text"),
        },
    )
    orders = TableStats(
        table_name="orders",
        relpages=1000,
        reltuples=100_000,
        heap_bytes=8_000_000,
        columns={
            "uid": ColumnStats("orders", "uid", "bigint", "integer"),
            "info_jsonb": ColumnStats("orders", "info_jsonb", "jsonb", "jsonb", is_jsonb=True),
        },
    )
    return {"materials_bench_v3": mat, "users": users, "orders": orders}


def test_ast_extraction_all_forms():
    cat = _mock_catalog()
    queries = [
        WorkloadQuery("Q_eq", "SELECT * FROM materials_bench_v3 WHERE material_id = 50000"),
        WorkloadQuery("Q_pre", "SELECT * FROM materials_bench_v3 WHERE chemical_formula LIKE 'MnS-%'"),
        WorkloadQuery("Q_fuzzy", "SELECT * FROM users WHERE bio ILIKE '%database%'"),
        WorkloadQuery("Q_func", "SELECT * FROM users WHERE lower(name) = 'alice'"),
        WorkloadQuery("Q_join", "SELECT * FROM orders o JOIN users u ON o.uid = u.id WHERE o.info_jsonb->'customer'->>'city' = 'Tokyo'"),
        WorkloadQuery("Q_jb_ct", "SELECT * FROM materials_bench_v3 WHERE properties @> '{\"a\":1}'::jsonb"),
        WorkloadQuery("Q_jb_ex", "SELECT * FROM materials_bench_v3 WHERE properties ? 'optical'"),
        WorkloadQuery("Q_arr", "SELECT * FROM materials_bench_v3 WHERE 'Mn' = ANY(elements)"),
        WorkloadQuery("Q_rng", "SELECT * FROM materials_bench_v3 WHERE temp_range && numrange(250, 400, '[)')"),
        WorkloadQuery("Q_comp", "SELECT * FROM materials_bench_v3 WHERE (basic_info).chemical_formula LIKE 'Mn%'"),
        WorkloadQuery(
            "Q_alias",
            "SELECT date_trunc('day', created_at) AS created_day, COUNT(*) "
            "FROM materials_bench_v3 WHERE created_at >= TIMESTAMP '2021-01-01' "
            "GROUP BY created_day ORDER BY created_day",
        ),
    ]

    assert extract_tables_from_sql(queries[4].sql) == ["orders", "users"]

    by_q = {q.qid: extract_predicates(q, cat) for q in queries}
    assert by_q["Q_eq"][0].predicate_kind == "eq"
    assert by_q["Q_pre"][0].predicate_kind == "prefix_like"
    assert by_q["Q_fuzzy"][0].predicate_kind == "fuzzy_like"
    assert by_q["Q_func"][0].predicate_kind == "func_expr"
    assert by_q["Q_func"][0].expr_sql == "lower(name)"

    join_kinds = {(p.table_name, p.column, p.predicate_kind) for p in by_q["Q_join"]}
    assert ("orders", "uid", "join") in join_kinds
    assert ("users", "id", "join") in join_kinds
    assert ("orders", "info_jsonb", "eq") in join_kinds

    assert by_q["Q_jb_ct"][0].predicate_kind == "jsonb_contains"
    assert by_q["Q_jb_ex"][0].predicate_kind == "jsonb_exists"
    assert by_q["Q_arr"][0].predicate_kind == "array_any"
    assert by_q["Q_rng"][0].predicate_kind == "range_overlap"
    assert by_q["Q_comp"][0].expr_kind == "composite"
    assert by_q["Q_comp"][0].data_type == "text"
    assert by_q["Q_comp"][0].predicate_kind == "prefix_like"

    # Q_alias 的 ORDER BY created_day 别名不应被误提取为表列
    alias_cols = {p.column for p in by_q["Q_alias"]}
    assert alias_cols == {"created_at"}, alias_cols
    print("  ✓ test_ast_extraction_all_forms")


def test_11_mapping_rules_and_multi_candidates():
    cat = _mock_catalog()
    queries = [
        WorkloadQuery("Q1", "SELECT * FROM materials_bench_v3 WHERE created_at >= TIMESTAMP '2021-01-01' AND created_at < TIMESTAMP '2021-02-01'"),
        WorkloadQuery("Q2", "SELECT * FROM materials_bench_v3 WHERE properties @> '{\"a\":1}'::jsonb"),
        WorkloadQuery("Q3", "SELECT * FROM materials_bench_v3 WHERE properties ? 'optical'"),
        WorkloadQuery("Q4", "SELECT * FROM materials_bench_v3 WHERE tmit_k > 250 ORDER BY tmit_k DESC LIMIT 50"),
        WorkloadQuery("Q5", "SELECT * FROM materials_bench_v3 WHERE chemical_formula LIKE 'MnS-%'"),
        WorkloadQuery("Q6", "SELECT * FROM users WHERE bio ILIKE '%db%' AND lower(name) = 'bob'"),
        WorkloadQuery("Q7", "SELECT * FROM materials_bench_v3 WHERE dopants @> ARRAY['La']::text[]"),
        WorkloadQuery("Q8", "SELECT * FROM materials_bench_v3 WHERE temp_range && numrange(250, 400, '[)')"),
        WorkloadQuery("Q9", "SELECT * FROM materials_bench_v3 WHERE (basic_info).chemical_formula LIKE 'Mn%'"),
        WorkloadQuery("Q10", "SELECT * FROM materials_bench_v3 WHERE material_class = '热电材料' AND created_at >= TIMESTAMP '2021-01-01'"),
    ]
    preds = [p for q in queries for p in extract_predicates(q, cat)]
    gen = CandidateGenerator()
    cands = gen.generate(preds, cat)

    # 1. created_at 应同时生成 B-Tree 和 BRIN
    created_ams = {c.access_method for c in cands if c.columns == ("created_at",)}
    assert {"btree", "brin"} <= created_ams, created_ams

    # 2. properties @> 应同时生成 jsonb_path_ops 和 jsonb_ops
    prop_ops = {c.opclass for c in cands if c.columns == ("properties",) and c.access_method == "gin"}
    assert {"jsonb_path_ops", "jsonb_ops"} == prop_ops, prop_ops

    # 3. 稀疏列 tmit_k 应生成普通与部分索引（WHERE tmit_k IS NOT NULL）
    tmit_partials = [c for c in cands if c.columns == ("tmit_k",) and "IS NOT NULL" in c.partial_predicate]
    assert len(tmit_partials) >= 1

    # 4. 前缀 LIKE → text_pattern_ops；模糊 ILIKE → gin_trgm_ops；函数 → lower(name)
    assert any(c.columns == ("chemical_formula",) and c.opclass == "text_pattern_ops" for c in cands)
    assert any(c.columns == ("bio",) and c.access_method == "gin" and c.opclass == "gin_trgm_ops" for c in cands)
    assert any(c.expr_kind == "func" and "lower(name)" in c.ddl for c in cands)

    # 5. 区间 → GiST + SP-GiST；数组 → GIN；复合类型 → 表达式索引
    rng_ams = {c.access_method for c in cands if c.columns == ("temp_range",)}
    assert {"gist", "spgist"} <= rng_ams, rng_ams
    assert any(c.columns == ("dopants",) and c.access_method == "gin" for c in cands)
    assert any(c.expr_kind == "composite" and "text_pattern_ops" in c.ddl for c in cands)

    # 6. 多列复合 B-Tree：(material_class, created_at)
    assert any(c.columns == ("material_class", "created_at") and c.access_method == "btree" for c in cands)

    # 7. supported_by_what_if 标志：btree/brin True，gin/gist/spgist False
    for c in cands:
        if c.access_method in ("btree", "brin"):
            assert c.supported_by_what_if is True, c
        elif c.access_method in ("gin", "gist", "spgist"):
            assert c.supported_by_what_if is False, c

    # 8. 实施例二：全代理能力矩阵
    all_proxy_gen = CandidateGenerator(capability_matrix={})
    proxy_cands = all_proxy_gen.generate(preds, cat)
    assert all(not c.supported_by_what_if for c in proxy_cands)
    print(f"  ✓ test_11_mapping_rules_and_multi_candidates (generated={len(cands)})")


def test_semantic_pruning_and_relevance_matrix():
    cat = _mock_catalog()
    queries = [
        WorkloadQuery("Q_jb_ct", "SELECT * FROM materials_bench_v3 WHERE properties @> '{\"a\":1}'::jsonb"),
        WorkloadQuery("Q_jb_ex", "SELECT * FROM materials_bench_v3 WHERE properties ? 'optical'"),
        WorkloadQuery("Q_order_only", "SELECT * FROM materials_bench_v3 ORDER BY tmit_k DESC LIMIT 10"),
        WorkloadQuery("Q_tmit_range", "SELECT * FROM materials_bench_v3 WHERE tmit_k > 250 ORDER BY tmit_k DESC LIMIT 10"),
        WorkloadQuery("Q_created_order", "SELECT * FROM materials_bench_v3 ORDER BY created_at DESC LIMIT 10"),
        WorkloadQuery("Q_created_range", "SELECT * FROM materials_bench_v3 WHERE created_at >= TIMESTAMP '2021-01-01'"),
        WorkloadQuery("Q_like", "SELECT * FROM materials_bench_v3 WHERE chemical_formula LIKE 'MnS-%'"),
        WorkloadQuery("Q_eq_formula", "SELECT * FROM materials_bench_v3 WHERE chemical_formula = 'MnS-001'"),
    ]
    preds_by_q = {q.qid: extract_predicates(q, cat) for q in queries}
    all_preds = [p for lst in preds_by_q.values() for p in lst]
    cands = CandidateGenerator().generate(all_preds, cat)
    mat = build_relevance_matrix(cands, queries, preds_by_q)

    # 校验 jsonb_path_ops 不支持 ? 键存在，而 jsonb_ops 两者都支持
    c_path = next(c for c in cands if c.columns == ("properties",) and c.opclass == "jsonb_path_ops")
    c_ops = next(c for c in cands if c.columns == ("properties",) and c.opclass == "jsonb_ops")
    assert mat.get(c_path.candidate_id, "Q_jb_ct") == 1
    assert mat.get(c_path.candidate_id, "Q_jb_ex") == 0
    assert mat.get(c_ops.candidate_id, "Q_jb_ct") == 1
    assert mat.get(c_ops.candidate_id, "Q_jb_ex") == 1

    # 校验部分索引 WHERE tmit_k IS NOT NULL 仅适用于带过滤的 Q_tmit_range，不适用于无过滤的 Q_order_only
    c_part = next(c for c in cands if c.columns == ("tmit_k",) and c.partial_predicate)
    assert is_candidate_applicable(c_part, preds_by_q["Q_tmit_range"]) is True
    assert is_candidate_applicable(c_part, preds_by_q["Q_order_only"]) is False

    # 校验 BRIN 不适用于纯 ORDER BY，只适用于范围过滤
    c_brin = next(c for c in cands if c.columns == ("created_at",) and c.access_method == "brin")
    assert mat.get(c_brin.candidate_id, "Q_created_range") == 1
    assert mat.get(c_brin.candidate_id, "Q_created_order") == 0

    # 校验普通 B-Tree 不支持 prefix_like，而 text_pattern_ops 支持 prefix_like 和 eq
    c_plain = next(c for c in cands if c.columns == ("chemical_formula",) and c.opclass == "")
    c_pat = next(c for c in cands if c.columns == ("chemical_formula",) and c.opclass == "text_pattern_ops")
    assert mat.get(c_plain.candidate_id, "Q_like") == 0
    assert mat.get(c_pat.candidate_id, "Q_like") == 1
    assert mat.get(c_pat.candidate_id, "Q_eq_formula") == 1

    # 剪枝率应较高（绝大多数无关候选-查询对被剔除）
    assert mat.pruning_ratio > 0.70, mat.pruning_ratio
    print(f"  ✓ test_semantic_pruning_and_relevance_matrix (pruning={mat.pruning_ratio*100:.1f}%)")


def test_proxy_pending_interface():
    cat = _mock_catalog()
    q = WorkloadQuery("Q1", "SELECT * FROM materials_bench_v3 WHERE dopants @> ARRAY['La']::text[]")
    cands = CandidateGenerator().generate(extract_predicates(q, cat), cat)
    gin_cand = cands[0]
    assert gin_cand.supported_by_what_if is False

    proxy = PendingProxyEstimator()
    ests = proxy.estimate_candidate(gin_cand, [q], {"Q1": 12345.0}, [])
    assert len(ests) == 1
    assert ests[0].channel == "proxy_pending"
    assert ests[0].baseline_cost == 12345.0
    assert ests[0].with_index_cost is None
    print("  ✓ test_proxy_pending_interface")


def main():
    print("Running Phase 1 unit tests...")
    test_ast_extraction_all_forms()
    test_11_mapping_rules_and_multi_candidates()
    test_semantic_pruning_and_relevance_matrix()
    test_proxy_pending_interface()
    print("\nAll Phase 1 tests passed. ✓")


if __name__ == "__main__":
    main()
