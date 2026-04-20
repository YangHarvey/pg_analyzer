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


def test_decision_materialize():
    """高调用、高 saved、低 maint → materialize。"""
    cfg = CostModelConfig()
    hot = _hot(calls=200, avg=10.0)       # saved=200*10*(1-0.1)=1800
    ws = _ws(rate=0.0, rows=10000)         # maint=0 + 10000*0.001=10
    d = compute_field_decision(hot, ws, presence_rate=0.5, weighted_alpha=0.10, cfg=cfg)
    assert d.decision == "materialize", (d.decision, d.reason)
    assert d.net_benefit > cfg.NET_BENEFIT_THRESHOLD
    print(f"  ✓ test_decision_materialize  net={d.net_benefit:.1f}  reason={d.reason}")


def test_decision_skip_low_calls():
    """calls 过少 → skip。"""
    cfg = CostModelConfig()
    hot = _hot(calls=3, avg=10.0)
    ws = _ws()
    d = compute_field_decision(hot, ws, presence_rate=0.5, weighted_alpha=0.10, cfg=cfg)
    assert d.decision == "skip"
    assert "watch_min" in d.reason
    print(f"  ✓ test_decision_skip_low_calls  reason={d.reason}")


def test_decision_skip_no_benefit():
    """maint > saved → skip。"""
    cfg = CostModelConfig()
    hot = _hot(calls=200, avg=0.1)         # saved=200*0.1*0.9=18
    ws = _ws(rate=10.0, rows=10_000_000)    # maint 很大
    d = compute_field_decision(hot, ws, presence_rate=1.0, weighted_alpha=0.10, cfg=cfg)
    assert d.decision == "skip", (d.decision, d.reason)
    assert "≤ 0" in d.reason or "net_benefit" in d.reason
    print(f"  ✓ test_decision_skip_no_benefit  net={d.net_benefit:.1f}  reason={d.reason}")


def test_decision_watch_low_confidence():
    """有收益但 calls 不足 materialize 阈值 → watch。"""
    cfg = CostModelConfig()
    # calls=10（在 WATCH_MIN_CALLS=5 和 MATERIALIZE_MIN_CALLS=30 之间）
    hot = _hot(calls=10, avg=100.0)        # saved=10*100*0.9=900
    ws = _ws(rows=1000)                     # maint≈1
    d = compute_field_decision(hot, ws, presence_rate=0.5, weighted_alpha=0.10, cfg=cfg)
    assert d.decision == "watch"
    assert "置信度不足" in d.reason
    print(f"  ✓ test_decision_watch_low_confidence  reason={d.reason}")


def test_decision_watch_low_benefit():
    """calls 足够但净收益没过门槛 → watch。"""
    cfg = CostModelConfig()
    # saved = 50 * 1.0 * 0.9 = 45；小于 threshold=1000
    hot = _hot(calls=50, avg=1.0)
    ws = _ws(rows=100)
    d = compute_field_decision(hot, ws, presence_rate=0.5, weighted_alpha=0.10, cfg=cfg)
    assert d.decision == "watch"
    assert "收益未达门槛" in d.reason
    print(f"  ✓ test_decision_watch_low_benefit  reason={d.reason}")


def main():
    print("Running Cost Model unit tests...")
    test_alpha_for_access()
    test_weighted_alpha_mixes_locations()
    test_decision_materialize()
    test_decision_skip_low_calls()
    test_decision_skip_no_benefit()
    test_decision_watch_low_confidence()
    test_decision_watch_low_benefit()
    print("\nAll tests passed. ✓")


if __name__ == "__main__":
    main()
