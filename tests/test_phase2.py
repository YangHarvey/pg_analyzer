"""Phase 2 单元测试（纯逻辑，无需数据库）。

覆盖：
  1. Mackert-Lohman 命中页近似与代理索引大小估计
  2. TypeAwareProxyEstimator 对 GIN (jsonb_path_ops vs jsonb_ops vs array) / GiST / SP-GiST / BRIN 的合理单调性
  3. 访问方法校正函数 G_t（含 BRIN 低相关性显著折减、GIN recheck 折减、GiST 重叠率折减、B-Tree ORDER BY 覆盖）
  4. top-k 按访问方法抽样选择逻辑 & 表名安全改写
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pg_advisor.calibrator import (
    apply_method_corrections,
    compute_correction_factor,
    select_top_k_per_am,
)
from pg_advisor.models import (
    BenefitEstimate,
    ColumnStats,
    IndexCandidate,
    Predicate,
    TableStats,
    WorkloadQuery,
)
from pg_advisor.proxy_estimator import (
    TypeAwareProxyEstimator,
    estimate_hit_heap_pages,
    estimate_proxy_index_bytes,
)
from pg_advisor.sampler import rewrite_table_name


class _FakeSandbox:
    """离线单测用假沙箱，返回可控的选择率与 GIN/GiST 特征。"""

    def __init__(self, sel_map, gin_stats=None, gist_stats=None):
        self.sel_map = sel_map
        self.gin_stats = gin_stats or {"avg_keys_per_row": 6.0, "element_cardinality": 200.0}
        self.gist_stats = gist_stats or {"overlap_rate": 0.15, "bbox_quality": 0.85}

    def measure_selectivity(self, table_name, query):
        return self.sel_map.get(query.qid, 0.05)

    def measure_gin_stats(self, table_name, column, data_type):
        return dict(self.gin_stats)

    def measure_gist_stats(self, table_name, column, data_type):
        return dict(self.gist_stats)


def _mock_catalog():
    ts = TableStats(
        table_name="materials_bench_v3",
        relpages=1_000_000,
        reltuples=10_000_000,
        heap_bytes=8_000_000_000,
        columns={
            "properties": ColumnStats("materials_bench_v3", "properties", "jsonb", "jsonb", is_jsonb=True, avg_width=300),
            "dopants": ColumnStats("materials_bench_v3", "dopants", "text[]", "text", is_array=True, avg_width=18),
            "pressure_range": ColumnStats("materials_bench_v3", "pressure_range", "numrange", "numrange", is_range=True, avg_width=14),
            "created_at": ColumnStats("materials_bench_v3", "created_at", "timestamp without time zone", "timestamp", avg_width=8, correlation=1.0),
            "random_ts": ColumnStats("materials_bench_v3", "random_ts", "timestamp without time zone", "timestamp", avg_width=8, correlation=0.2),
            "tmit_k": ColumnStats("materials_bench_v3", "tmit_k", "numeric(8,2)", "numeric", avg_width=6, null_frac=0.90, n_distinct=18000, correlation=0.0),
            "material_class": ColumnStats("materials_bench_v3", "material_class", "text", "text", avg_width=17, n_distinct=10, correlation=0.15),
        },
    )
    return {"materials_bench_v3": ts}


def test_hit_pages_and_proxy_size():
    p_low = estimate_hit_heap_pages(1_000_000, 10_000_000, 0.001)
    p_mid = estimate_hit_heap_pages(1_000_000, 10_000_000, 0.05)
    p_high = estimate_hit_heap_pages(1_000_000, 10_000_000, 0.50)
    assert 0 < p_low < p_mid < p_high <= 1_000_000

    cat = _mock_catalog()
    ts = cat["materials_bench_v3"]
    c_path = IndexCandidate("c1", "materials_bench_v3", ("properties",), ("properties",), "gin", "jsonb_path_ops")
    c_ops = IndexCandidate("c2", "materials_bench_v3", ("properties",), ("properties",), "gin", "jsonb_ops")
    c_brin = IndexCandidate("c3", "materials_bench_v3", ("created_at",), ("created_at",), "brin")

    sz_path = estimate_proxy_index_bytes(c_path, ts, ts.columns["properties"], avg_keys_per_row=10.0)
    sz_ops = estimate_proxy_index_bytes(c_ops, ts, ts.columns["properties"], avg_keys_per_row=10.0)
    sz_brin = estimate_proxy_index_bytes(c_brin, ts, ts.columns["created_at"])
    assert sz_brin < sz_path < sz_ops
    print("  ✓ test_hit_pages_and_proxy_size")


def test_proxy_estimator_selectivity_monotonicity():
    cat = _mock_catalog()
    q_sparse = WorkloadQuery("Q_sparse", "SELECT * FROM materials_bench_v3 WHERE dopants @> ARRAY['La']")
    q_dense = WorkloadQuery("Q_dense", "SELECT * FROM materials_bench_v3 WHERE dopants @> ARRAY['Common']")
    sb = _FakeSandbox({"Q_sparse": 0.01, "Q_dense": 0.45})
    est = TypeAwareProxyEstimator(sandbox=sb, catalog=cat)

    c_gin = IndexCandidate("c_gin", "materials_bench_v3", ("dopants",), ("dopants",), "gin", data_type="text[]")
    res = est.estimate_candidate(
        c_gin, [q_sparse, q_dense], {"Q_sparse": 1_200_000.0, "Q_dense": 1_200_000.0}, []
    )
    b_sparse = res[0].raw_benefit
    b_dense = res[1].raw_benefit
    assert b_sparse > b_dense, (b_sparse, b_dense)
    assert b_sparse > 500_000.0
    assert res[0].channel == "proxy"
    assert res[0].selectivity == 0.01
    print(f"  ✓ test_proxy_estimator_selectivity_monotonicity (sparse={b_sparse:.0f} > dense={b_dense:.0f})")


def test_correction_functions_table1():
    cat = _mock_catalog()

    # 1. BRIN 低物理相关性显著折减 vs 高物理相关性补偿
    c_brin_hi = IndexCandidate("b1", "materials_bench_v3", ("created_at",), ("created_at",), "brin")
    c_brin_lo = IndexCandidate("b2", "materials_bench_v3", ("random_ts",), ("random_ts",), "brin")
    e_hi = BenefitEstimate("b1", "Q1", "what_if", 1_000_000, 400_000, 600_000, selectivity=0.02)
    e_lo = BenefitEstimate("b2", "Q1", "what_if", 1_000_000, 400_000, 600_000, selectivity=0.02)
    rho_hi, _ = compute_correction_factor(c_brin_hi, e_hi, cat, [])
    rho_lo, _ = compute_correction_factor(c_brin_lo, e_lo, cat, [])
    assert rho_hi > 1.0 and rho_lo < 0.3, (rho_hi, rho_lo)

    # 2. GIN jsonb_path_ops 低 recheck > 高 recheck
    c_gin = IndexCandidate("g1", "materials_bench_v3", ("properties",), ("properties",), "gin", "jsonb_path_ops")
    e_g_clean = BenefitEstimate("g1", "Q9", "proxy", 1e6, 1e5, 9e5, selectivity=0.001, features={"recheck_ratio": 0.05})
    e_g_recheck = BenefitEstimate("g1", "Q11", "proxy", 1e6, 2e5, 8e5, selectivity=0.015, features={"recheck_ratio": 0.35})
    rho_clean, _ = compute_correction_factor(c_gin, e_g_clean, cat, [])
    rho_recheck, _ = compute_correction_factor(c_gin, e_g_recheck, cat, [])
    assert rho_clean > rho_recheck, (rho_clean, rho_recheck)

    # 3. GiST 高重叠率折减更重
    c_gist = IndexCandidate("gs1", "materials_bench_v3", ("pressure_range",), ("pressure_range",), "gist")
    e_ov_lo = BenefitEstimate("gs1", "Q13", "proxy", 1e6, 2e5, 8e5, features={"overlap_rate": 0.05, "recheck_ratio": 0.1})
    e_ov_hi = BenefitEstimate("gs1", "Q13", "proxy", 1e6, 2e5, 8e5, features={"overlap_rate": 0.80, "recheck_ratio": 0.4})
    rho_ov_lo, _ = compute_correction_factor(c_gist, e_ov_lo, cat, [])
    rho_ov_hi, _ = compute_correction_factor(c_gist, e_ov_hi, cat, [])
    assert rho_ov_lo > rho_ov_hi, (rho_ov_lo, rho_ov_hi)

    # 4. B-Tree ORDER BY 覆盖提升校正系数，低基数单列适度折减
    c_bt_ord = IndexCandidate("bt1", "materials_bench_v3", ("tmit_k",), ("tmit_k",), "btree")
    c_bt_low = IndexCandidate("bt2", "materials_bench_v3", ("material_class",), ("material_class",), "btree")
    e_bt1 = BenefitEstimate("bt1", "Q4", "what_if", 1e6, 100, 999_900)
    e_bt2 = BenefitEstimate("bt2", "Q2", "what_if", 1e6, 5e5, 500_000)
    pred_ord = [Predicate("Q4", "materials_bench_v3", "tmit_k", predicate_kind="order_by", sort_dir="DESC")]
    rho_ord, _ = compute_correction_factor(c_bt_ord, e_bt1, cat, pred_ord)
    rho_low, _ = compute_correction_factor(c_bt_low, e_bt2, cat, [])
    assert rho_ord > 1.0 and rho_low < 1.0, (rho_ord, rho_low)

    # 5. 批量应用校正
    ests = {"b1": [e_hi], "g1": [e_g_clean]}
    apply_method_corrections([c_brin_hi, c_gin], ests, cat, {})
    assert abs(e_hi.corrected_benefit - e_hi.raw_benefit * e_hi.correction_factor) < 1e-6
    print("  ✓ test_correction_functions_table1")


def test_top_k_selection_and_rewrite():
    cands = [
        IndexCandidate("c_a1", "materials_bench_v3", ("tmit_k",), ("tmit_k",), "btree"),
        IndexCandidate("c_a2", "materials_bench_v3", ("tmit_k",), ("tmit_k",), "btree", sort_dir="DESC"),
        IndexCandidate("c_b1", "materials_bench_v3", ("density",), ("density",), "btree"),
        IndexCandidate("c_g1", "materials_bench_v3", ("dopants",), ("dopants",), "gin"),
    ]
    ests = {
        "c_a1": [BenefitEstimate("c_a1", "Q1", "what_if", 1e6, 10, 9e5, corrected_benefit=9e5)],
        "c_a2": [BenefitEstimate("c_a2", "Q1", "what_if", 1e6, 10, 9e5, corrected_benefit=9e5)],
        "c_b1": [BenefitEstimate("c_b1", "Q2", "what_if", 1e6, 10, 8e5, corrected_benefit=8e5)],
        "c_g1": [BenefitEstimate("c_g1", "Q3", "proxy", 1e6, 1e5, 9e5, corrected_benefit=9e5)],
    }
    qs = [WorkloadQuery("Q1", ""), WorkloadQuery("Q2", ""), WorkloadQuery("Q3", "")]
    picked = select_top_k_per_am(cands, ests, qs, top_k=2)
    # btree top-2 应优先覆盖两个不同列（tmit_k + density）
    bt_cols = {c.columns[0] for c in picked["btree"]}
    assert bt_cols == {"tmit_k", "density"}, bt_cols
    assert len(picked["gin"]) == 1

    rewritten = rewrite_table_name(
        "SELECT * FROM materials_bench_v3 WHERE material_id = 1",
        "materials_bench_v3",
        "_pga_sample_materials_bench_v3",
    )
    assert "_pga_sample_materials_bench_v3" in rewritten
    assert "material_id" in rewritten
    print("  ✓ test_top_k_selection_and_rewrite")


def main():
    print("Running Phase 2 unit tests...")
    test_hit_pages_and_proxy_size()
    test_proxy_estimator_selectivity_monotonicity()
    test_correction_functions_table1()
    test_top_k_selection_and_rewrite()
    print("\nAll Phase 2 tests passed. ✓")


if __name__ == "__main__":
    main()
