"""Phase 3 单元测试（纯逻辑，无需数据库）。

覆盖：
  1. 多维代价模型 C_total = α·C_storage + β·C_build + γ·C_maint（含 ins/upd/del 与部分索引折算）
  2. 贪心循环同谓词竞争去重（绝不重复选择同一列的等价替代索引）
  3. 严格存储预算模式下的比值评分 Score_ratio（高性价比 BRIN / 部分索引胜出）
  4. 写密集工作负载下，高写放大 GIN 让位给低写维护方案
  5. 多条件异构组合查询残差衰减与最大索引数约束
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pg_advisor.models import (
    BenefitEstimate,
    CalibrationResult,
    ColumnStats,
    IndexCandidate,
    SampleMeasurement,
    TableStats,
    WorkloadQuery,
    WorkloadWriteProfile,
)
from pg_advisor.relevance import RelevanceMatrix
from pg_advisor.selector import GreedyIndexSelector, estimate_multidim_costs


def _mock_catalog():
    ts = TableStats(
        table_name="materials_bench_v3",
        relpages=1_000_000,
        reltuples=10_000_000,
        heap_bytes=9_000_000_000,
        columns={
            "created_at": ColumnStats("materials_bench_v3", "created_at", "timestamp without time zone", "timestamp", avg_width=8, correlation=1.0),
            "tmit_k": ColumnStats("materials_bench_v3", "tmit_k", "numeric(8,2)", "numeric", avg_width=6, null_frac=0.90),
            "properties": ColumnStats("materials_bench_v3", "properties", "jsonb", "jsonb", is_jsonb=True, avg_width=300),
            "dopants": ColumnStats("materials_bench_v3", "dopants", "text[]", "text", is_array=True, avg_width=18),
            "pressure_range": ColumnStats("materials_bench_v3", "pressure_range", "numrange", "numrange", is_range=True, avg_width=14),
        },
    )
    return {"materials_bench_v3": ts}


def _matrix_from_map(cands, qs, pairs):
    mat = RelevanceMatrix(
        candidate_ids=[c.candidate_id for c in cands],
        query_ids=[q.qid for q in qs],
    )
    for cid, qid in pairs:
        mat.nonzero_pairs.add((cid, qid))
        mat.cand_to_queries[cid].append(qid)
        mat.query_to_cands[qid].append(cid)
    return mat


def test_multidim_cost_model_and_partial_discount():
    cat = _mock_catalog()
    c_full = IndexCandidate("c_tmit_full", "materials_bench_v3", ("tmit_k",), ("tmit_k",), "btree")
    c_part = IndexCandidate(
        "c_tmit_part", "materials_bench_v3", ("tmit_k",), ("tmit_k",), "btree",
        partial_predicate="tmit_k IS NOT NULL",
    )
    c_brin = IndexCandidate("c_brin", "materials_bench_v3", ("created_at",), ("created_at",), "brin")
    c_gin = IndexCandidate("c_gin", "materials_bench_v3", ("properties",), ("properties",), "gin", "jsonb_path_ops")

    cal = CalibrationResult(
        delta_by_am={"btree": 0.0016, "brin": 0.0028, "gin": 0.0021},
        measurements={
            "c_tmit_full": SampleMeasurement(
                "c_tmit_full", "btree", "materials_bench_v3", 100_000, 10_000_000, 100.0,
                est_full_index_bytes=250 * 1024 * 1024, est_full_build_time_ms=8000.0,
                c_ins_ms=0.003, c_upd_ms=0.002, c_del_ms=0.0005,
            ),
            "c_brin": SampleMeasurement(
                "c_brin", "brin", "materials_bench_v3", 100_000, 10_000_000, 100.0,
                est_full_index_bytes=2 * 1024 * 1024, est_full_build_time_ms=2000.0,
                c_ins_ms=0.0001, c_upd_ms=0.0001, c_del_ms=0.0,
            ),
            "c_gin": SampleMeasurement(
                "c_gin", "gin", "materials_bench_v3", 100_000, 10_000_000, 100.0,
                est_full_index_bytes=600 * 1024 * 1024, est_full_build_time_ms=30000.0,
                c_ins_ms=0.006, c_upd_ms=0.004, c_del_ms=0.001,
            ),
        },
    )
    ests = {
        "c_tmit_full": [BenefitEstimate("c_tmit_full", "Q4", "what_if", 1e6, 10, 1e6, est_index_bytes=250 * 1024 * 1024, calibrated_benefit=2000.0)],
        "c_tmit_part": [BenefitEstimate("c_tmit_part", "Q4", "what_if", 1e6, 10, 1e6, est_index_bytes=25 * 1024 * 1024, calibrated_benefit=2000.0)],
        "c_brin": [BenefitEstimate("c_brin", "Q15", "what_if", 1e6, 1e5, 9e5, est_index_bytes=2 * 1024 * 1024, calibrated_benefit=4000.0)],
        "c_gin": [BenefitEstimate("c_gin", "Q9", "proxy", 1e6, 1e4, 9.9e5, est_index_bytes=600 * 1024 * 1024, calibrated_benefit=5000.0)],
    }
    wp = {"materials_bench_v3": WorkloadWriteProfile("materials_bench_v3", 100_000, 100_000, 10_000)}
    costs = estimate_multidim_costs([c_full, c_part, c_brin, c_gin], ests, cal, cat, wp)

    # 验证 C_total: BRIN << partial B-Tree < full B-Tree < GIN
    assert costs["c_brin"].c_total < costs["c_tmit_part"].c_total < costs["c_tmit_full"].c_total < costs["c_gin"].c_total
    # 验证写维护：部分索引因 null_frac=0.90，维护远低于全表 B-Tree
    assert costs["c_tmit_part"].c_maint < costs["c_tmit_full"].c_maint * 0.25
    print("  ✓ test_multidim_cost_model_and_partial_discount")


def test_greedy_dedup_competing_indexes_and_budget_ratio():
    cat = _mock_catalog()
    c_cr_bt = IndexCandidate("cr_bt", "materials_bench_v3", ("created_at",), ("created_at",), "btree", reason="created_at B-Tree")
    c_cr_brin = IndexCandidate("cr_brin", "materials_bench_v3", ("created_at",), ("created_at",), "brin", reason="created_at BRIN")
    c_jb_path = IndexCandidate("jb_path", "materials_bench_v3", ("properties",), ("properties",), "gin", "jsonb_path_ops", reason="jsonb_path_ops")
    c_jb_ops = IndexCandidate("jb_ops", "materials_bench_v3", ("properties",), ("properties",), "gin", "jsonb_ops", reason="jsonb_ops")
    c_dop = IndexCandidate("dop_gin", "materials_bench_v3", ("dopants",), ("dopants",), "gin", reason="dopants GIN")

    cands = [c_cr_bt, c_cr_brin, c_jb_path, c_jb_ops, c_dop]
    qs = [WorkloadQuery("Q15", ""), WorkloadQuery("Q9", ""), WorkloadQuery("Q7", "")]
    mat = _matrix_from_map(
        cands, qs,
        [("cr_bt", "Q15"), ("cr_brin", "Q15"), ("jb_path", "Q9"), ("jb_ops", "Q9"), ("dop_gin", "Q7")],
    )
    ests = {
        "cr_bt": [BenefitEstimate("cr_bt", "Q15", "what_if", 1e6, 1e4, 9.9e5, est_index_bytes=220 * 1024 * 1024, calibrated_benefit=4500.0)],
        "cr_brin": [BenefitEstimate("cr_brin", "Q15", "what_if", 1e6, 2e5, 8e5, est_index_bytes=2 * 1024 * 1024, calibrated_benefit=4200.0)],
        "jb_path": [BenefitEstimate("jb_path", "Q9", "proxy", 1e6, 1e4, 9.9e5, est_index_bytes=600 * 1024 * 1024, calibrated_benefit=6000.0)],
        "jb_ops": [BenefitEstimate("jb_ops", "Q9", "proxy", 1e6, 1e4, 9.9e5, est_index_bytes=1800 * 1024 * 1024, calibrated_benefit=5900.0)],
        "dop_gin": [BenefitEstimate("dop_gin", "Q7", "proxy", 1e6, 1e4, 9.9e5, est_index_bytes=22 * 1024 * 1024, calibrated_benefit=4000.0)],
    }
    wp = {"materials_bench_v3": WorkloadWriteProfile("materials_bench_v3", 10_000, 10_000, 1_000)}
    costs = estimate_multidim_costs(cands, ests, None, cat, wp)

    sel = GreedyIndexSelector()

    # 1. 严格预算（100 MB）：必须用 Score_ratio 优先选出 BRIN (2MB) + dopants GIN (22MB)，跳过 220MB B-Tree 和 600MB/1800MB JSONB GIN
    res_tight = sel.select(cands, qs, mat, ests, costs, storage_budget_mb=100.0)
    picked_tight = [s.candidate.candidate_id for s in res_tight.selected]
    assert res_tight.strict_budget_mode is True
    assert picked_tight == ["cr_brin", "dop_gin"], picked_tight
    assert res_tight.total_storage_bytes <= 100 * 1024 * 1024

    # 2. 宽松预算：每列只选最优的那个（jb_path 胜过 jb_ops；cr_brin 或 cr_bt 只选一个，不会两个都选！）
    res_open = sel.select(cands, qs, mat, ests, costs)
    picked_open = [s.candidate.candidate_id for s in res_open.selected]
    assert "jb_path" in picked_open and "jb_ops" not in picked_open, picked_open
    assert not ("cr_bt" in picked_open and "cr_brin" in picked_open), picked_open
    assert "dop_gin" in picked_open
    print(f"  ✓ test_greedy_dedup_competing_indexes_and_budget_ratio (tight={picked_tight}, open={picked_open})")


def test_write_heavy_penalizes_expensive_gin():
    cat = _mock_catalog()
    c_gin = IndexCandidate("jb_ops", "materials_bench_v3", ("properties",), ("properties",), "gin", "jsonb_ops")
    c_brin = IndexCandidate("cr_brin", "materials_bench_v3", ("created_at",), ("created_at",), "brin")
    qs = [WorkloadQuery("Q9", ""), WorkloadQuery("Q15", "")]
    mat = _matrix_from_map([c_gin, c_brin], qs, [("jb_ops", "Q9"), ("cr_brin", "Q15")])
    ests = {
        "jb_ops": [BenefitEstimate("jb_ops", "Q9", "proxy", 1e6, 1e4, 9.9e5, est_index_bytes=1000 * 1024 * 1024, calibrated_benefit=3000.0)],
        "cr_brin": [BenefitEstimate("cr_brin", "Q15", "what_if", 1e6, 2e5, 8e5, est_index_bytes=2 * 1024 * 1024, calibrated_benefit=2500.0)],
    }
    # 极端写密集：100 万次写操作 → GIN 写维护超过读收益被淘汰，BRIN 几乎免维护保留！
    wp_heavy = {"materials_bench_v3": WorkloadWriteProfile("materials_bench_v3", 500_000, 500_000, 100_000)}
    costs = estimate_multidim_costs([c_gin, c_brin], ests, None, cat, wp_heavy, gamma=1.0)
    res = GreedyIndexSelector().select([c_gin, c_brin], qs, mat, ests, costs)
    picked = [s.candidate.candidate_id for s in res.selected]
    assert picked == ["cr_brin"], (picked, costs["jb_ops"], costs["cr_brin"])
    print("  ✓ test_write_heavy_penalizes_expensive_gin")


def test_hetero_combo_residual_decay_and_max_indexes():
    cat = _mock_catalog()
    c_dop = IndexCandidate("dop", "materials_bench_v3", ("dopants",), ("dopants",), "gin")
    c_pr = IndexCandidate("pr", "materials_bench_v3", ("pressure_range",), ("pressure_range",), "gist")
    qs = [WorkloadQuery("Q20", ""), WorkloadQuery("Q13", "")]
    mat = _matrix_from_map([c_dop, c_pr], qs, [("dop", "Q20"), ("pr", "Q20"), ("pr", "Q13")])
    ests = {
        "dop": [BenefitEstimate("dop", "Q20", "proxy", 1e6, 1e5, 9e5, est_index_bytes=22 * 1024 * 1024, calibrated_benefit=2000.0)],
        "pr": [
            BenefitEstimate("pr", "Q20", "proxy", 1e6, 2e5, 8e5, est_index_bytes=600 * 1024 * 1024, calibrated_benefit=1800.0),
            BenefitEstimate("pr", "Q13", "proxy", 1e6, 1e5, 9e5, est_index_bytes=600 * 1024 * 1024, calibrated_benefit=2200.0),
        ],
    }
    wp = {"materials_bench_v3": WorkloadWriteProfile("materials_bench_v3", 1000, 500, 100)}
    costs = estimate_multidim_costs([c_dop, c_pr], ests, None, cat, wp)

    # max_indexes=1 时只选 1 个
    res_1 = GreedyIndexSelector().select([c_dop, c_pr], qs, mat, ests, costs, max_indexes=1)
    assert len(res_1.selected) == 1

    # 无上限时两个异构索引都能选：pr (Q20+Q13=4000ms) 先入选，dop 在 Q20 上经历残差衰减（< 2000ms）
    res_all = GreedyIndexSelector().select([c_dop, c_pr], qs, mat, ests, costs)
    assert len(res_all.selected) == 2
    first, second = res_all.selected[0], res_all.selected[1]
    assert first.candidate.candidate_id == "pr"
    assert second.candidate.candidate_id == "dop"
    assert 0.0 < second.marginal_benefit_ms < 2000.0, second.marginal_benefit_ms
    print(f"  ✓ test_hetero_combo_residual_decay_and_max_indexes (2nd gain={second.marginal_benefit_ms:.1f}ms < 2000ms)")


def main():
    print("Running Phase 3 unit tests...")
    test_multidim_cost_model_and_partial_discount()
    test_greedy_dedup_competing_indexes_and_budget_ratio()
    test_write_heavy_penalizes_expensive_gin()
    test_hetero_combo_residual_decay_and_max_indexes()
    print("\nAll Phase 3 tests passed. ✓")


if __name__ == "__main__":
    main()
