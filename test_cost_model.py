"""Cost Model 单元测试（纯逻辑，无需数据库）。

运行：
  python test_cost_model.py
"""

from config import CostModelConfig
from cost_model import (
    alpha_for_access,
    compute_field_decision,
    weighted_alpha_for_field,
)
from extractor import extract_field_accesses
from index_advisor import (
    generate_column_ddl,
    generate_ddl,
    generate_ddl_jsonb,
    get_write_amplification,
    recommend_index,
)
from models import FieldAccess, HotspotField, QueryStat, WriteStats


def _hot(calls=200, avg=10.0) -> HotspotField:
    return HotspotField(
        table_name="orders",
        base_column="info",
        field_path="customer.city",
        total_calls=calls,
        total_exec_time=calls * avg,
        avg_exec_time=avg,
        score=0.0,
        status="hot",
        operator="=",
        field_type="text",
    )


def _ws(rate=0.0, rows=10000) -> WriteStats:
    return WriteStats(
        table_name="orders",
        n_tup_ins=0, n_tup_upd=0, n_tup_del=0,
        row_count=rows, elapsed_seconds=1.0, table_write_rate=rate,
    )


def test_alpha_for_access():
    cfg = CostModelConfig()
    a1 = FieldAccess(1, "orders", "info", "customer.city", "WHERE", True)
    assert alpha_for_access(a1, cfg) == cfg.ALPHA_WHERE_CONTAINMENT

    a2 = FieldAccess(2, "orders", "info", "customer.city", "WHERE", False)
    assert alpha_for_access(a2, cfg) == cfg.ALPHA_WHERE_DEFAULT

    a3 = FieldAccess(3, "orders", "info", "customer.id", "SELECT", False)
    assert alpha_for_access(a3, cfg) == cfg.ALPHA_SELECT_DEFAULT
    print("  ✓ test_alpha_for_access")


def test_weighted_alpha_mixes_locations():
    """同一字段出现在 WHERE 和 SELECT：calls 多的一侧权重更大。"""
    cfg = CostModelConfig()
    accs = [
        FieldAccess(1, "orders", "info", "x", "WHERE", False),   # α=0.20
        FieldAccess(2, "orders", "info", "x", "SELECT", False),  # α=0.40
    ]
    stats = {
        1: QueryStat(1, "q1", calls=100, total_exec_time=0, mean_exec_time=0, rows=0),
        2: QueryStat(2, "q2", calls=100, total_exec_time=0, mean_exec_time=0, rows=0),
    }
    got = weighted_alpha_for_field(accs, stats, cfg)
    assert abs(got - 0.30) < 1e-9, got

    # calls 不平衡：WHERE 100 次，SELECT 1 次 → 接近 0.20
    stats[2] = QueryStat(2, "q2", calls=1, total_exec_time=0, mean_exec_time=0, rows=0)
    got = weighted_alpha_for_field(accs, stats, cfg)
    assert abs(got - (0.20 * 100 + 0.40 * 1) / 101) < 1e-9, got
    print("  ✓ test_weighted_alpha_mixes_locations")

    # 同一条 SQL 同时出现在 SELECT 和 WHERE：用 WHERE 的 α
    mixed = [
        FieldAccess(7, "materials_bench_v3", "basic_info", "chemical_formula", "SELECT", False, "="),
        FieldAccess(7, "materials_bench_v3", "basic_info", "chemical_formula", "WHERE", False, "LIKE"),
    ]
    stats[7] = QueryStat(7, "q7", calls=10, total_exec_time=100, mean_exec_time=10, rows=1)
    got = weighted_alpha_for_field(mixed, stats, cfg)
    assert abs(got - cfg.ALPHA_WHERE_DEFAULT) < 1e-9, got


def test_decision_create_index():
    """高调用、高 saved、低 maint → create_index。"""
    cfg = CostModelConfig()
    hot = _hot(calls=200, avg=10.0)       # saved=200*10*(1-0.1)=1800
    ws = _ws(rate=0.0, rows=10000)         # maint=0 + 10000*0.001=10
    d = compute_field_decision(
        hot, ws, presence_rate=0.5, weighted_alpha=0.10,
        index_type="btree", operator="=", field_type="text", cfg=cfg,
    )
    assert d.decision == "create_index", (d.decision, d.reason)
    assert d.net_benefit > cfg.NET_BENEFIT_THRESHOLD
    assert d.index_type == "btree"
    print(f"  ✓ test_decision_create_index  net={d.net_benefit:.1f}  reason={d.reason}")


def test_decision_skip_low_calls():
    """calls 过少 → skip。"""
    cfg = CostModelConfig()
    hot = _hot(calls=3, avg=10.0)
    ws = _ws()
    d = compute_field_decision(
        hot, ws, presence_rate=0.5, weighted_alpha=0.10,
        index_type="btree", operator="=", field_type="text", cfg=cfg,
    )
    assert d.decision == "skip"
    assert "min_calls" in d.reason
    print(f"  ✓ test_decision_skip_low_calls  reason={d.reason}")


def test_decision_skip_no_benefit():
    """maint > saved → skip（写频率高时索引维护成本太大）。"""
    cfg = CostModelConfig()
    hot = _hot(calls=200, avg=0.1)         # saved=200*0.1*0.9=18
    ws = _ws(rate=10.0, rows=10_000_000)    # maint 很大
    d = compute_field_decision(
        hot, ws, presence_rate=1.0, weighted_alpha=0.10,
        index_type="gin", operator="@>", field_type="jsonb", cfg=cfg,
    )
    assert d.decision == "skip", (d.decision, d.reason)
    assert "≤ 0" in d.reason or "net_benefit" in d.reason
    print(f"  ✓ test_decision_skip_no_benefit  net={d.net_benefit:.1f}  reason={d.reason}")


def test_decision_skip_low_benefit():
    """有收益但净收益未达门槛 → skip。"""
    cfg = CostModelConfig()
    # saved = 50 * 1.0 * 0.9 = 45；小于 threshold=1000
    hot = _hot(calls=50, avg=1.0)
    ws = _ws(rows=100)
    d = compute_field_decision(
        hot, ws, presence_rate=0.5, weighted_alpha=0.10,
        index_type="btree", operator="=", field_type="text", cfg=cfg,
    )
    assert d.decision == "skip"
    assert "收益未达门槛" in d.reason
    print(f"  ✓ test_decision_skip_low_benefit  reason={d.reason}")


def test_write_amplification():
    """GIN 索引写放大系数=4，应使 maintenance_cost 更高。"""
    cfg = CostModelConfig()
    hot = _hot(calls=200, avg=10.0)
    ws = _ws(rate=5.0, rows=10000)

    # btree: w_amp=1.0
    d_btree = compute_field_decision(
        hot, ws, presence_rate=1.0, weighted_alpha=0.10,
        index_type="btree", operator="=", field_type="text", cfg=cfg,
    )
    # gin: w_amp=4.0
    d_gin = compute_field_decision(
        hot, ws, presence_rate=1.0, weighted_alpha=0.10,
        index_type="gin", operator="@>", field_type="jsonb", cfg=cfg,
    )
    assert d_gin.maintenance_cost > d_btree.maintenance_cost
    assert get_write_amplification("gin") == 4.0
    assert get_write_amplification("btree") == 1.0
    print(f"  ✓ test_write_amplification  btree_maint={d_btree.maintenance_cost:.1f}  gin_maint={d_gin.maintenance_cost:.1f}")


def test_recommend_index():
    """索引类型推荐逻辑测试。"""
    # 标量等值 → btree
    assert recommend_index("text", "=") == "btree"
    assert recommend_index("int4", ">") == "btree"
    assert recommend_index("text", "LIKE") == "btree"

    # 包含操作 → gin
    assert recommend_index("jsonb", "@>") == "gin"
    assert recommend_index("text[]", "&&") == "gin"

    # 数组类型 → gin（即使操作符是 =）
    assert recommend_index("text[]", "=") == "gin"
    assert recommend_index("jsonb", "=") == "gin"

    # 空间类型 → gist
    assert recommend_index("geometry", "=") == "gist"
    assert recommend_index("point", ">") == "gist"

    # range → gist；时间范围 → brin
    assert recommend_index("numrange", "&&") == "gist"
    assert recommend_index("numrange", "@>") == "gist"
    assert recommend_index("timestamp without time zone", ">=") == "brin"
    assert recommend_index("timestamp without time zone", "=") == "btree"

    print("  ✓ test_recommend_index")


def test_generate_ddl():
    """DDL 生成测试。"""
    # 复合类型
    ddl = generate_ddl("orders", "info", "customer.city", "btree")
    assert "CREATE INDEX" in ddl
    assert "orders" in ddl
    assert "((info).customer.city)" in ddl
    assert "USING" not in ddl  # btree 不需要 USING

    ddl_gin = generate_ddl("orders", "info", "tags", "gin")
    assert "USING gin" in ddl_gin

    # JSONB 路径
    ddl_jsonb = generate_ddl_jsonb("orders", "info", "customer.city", "btree")
    assert "CREATE INDEX" in ddl_jsonb
    assert "->>" in ddl_jsonb

    print("  ✓ test_generate_ddl")


def test_materials_bench_extraction():
    """v3 workload 里的顶层列、数组、range、jsonb、复合字段都能抽出来。"""
    samples = [
        (
            "SELECT material_id FROM materials_bench_v3 WHERE material_class = $1",
            {("material_class", "", "=")},
        ),
        (
            "SELECT material_id FROM materials_bench_v3 WHERE chemical_formula LIKE $1",
            {("chemical_formula", "", "LIKE")},
        ),
        (
            "SELECT material_id FROM materials_bench_v3 WHERE elements @> $1",
            {("elements", "", "@>")},
        ),
        (
            "SELECT material_id FROM materials_bench_v3 WHERE temp_range && $1",
            {("temp_range", "", "&&")},
        ),
        (
            "SELECT material_id FROM materials_bench_v3 "
            "WHERE properties @> $1 AND temp_range @> $2",
            {("properties", "", "@>"), ("temp_range", "", "@>")},
        ),
        (
            "SELECT material_id FROM materials_bench_v3 "
            "WHERE (basic_info).chemical_formula LIKE $1",
            {("basic_info", "chemical_formula", "LIKE")},
        ),
        (
            "SELECT material_id FROM materials_bench_v3 WHERE tmit_k > $1 "
            "ORDER BY tmit_k DESC LIMIT $2",
            {("tmit_k", "", "DESC")},
        ),
        (
            "SELECT material_id FROM materials_bench_v3 ORDER BY density DESC LIMIT $1",
            {("density", "", "DESC")},
        ),
    ]
    for sql, expected in samples:
        got = {
            (a.base_column, a.field_path, a.operator)
            for a in extract_field_accesses(sql, 1)
        }
        assert expected <= got, (sql, got, expected)

    gin = generate_column_ddl("materials_bench_v3", "elements", "gin", "@>", "text[]")
    assert "USING gin (elements)" in gin
    gist = generate_column_ddl("materials_bench_v3", "temp_range", "gist", "&&", "numrange")
    assert "USING gist (temp_range)" in gist
    like = generate_column_ddl(
        "materials_bench_v3", "chemical_formula", "btree", "LIKE", "text"
    )
    assert "text_pattern_ops" in like
    brin = generate_column_ddl(
        "materials_bench_v3", "created_at", "brin", ">=", "timestamp without time zone"
    )
    assert "USING brin (created_at)" in brin
    print("  ✓ test_materials_bench_extraction")


def main():
    print("Running Cost Model + Index Advisor unit tests...")
    test_alpha_for_access()
    test_weighted_alpha_mixes_locations()
    test_decision_create_index()
    test_decision_skip_low_calls()
    test_decision_skip_no_benefit()
    test_decision_skip_low_benefit()
    test_write_amplification()
    test_recommend_index()
    test_generate_ddl()
    test_materials_bench_extraction()
    print("\nAll tests passed. ✓")


if __name__ == "__main__":
    main()
