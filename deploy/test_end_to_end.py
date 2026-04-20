"""端到端 dry run：mock pg_stat_statements 数据，跑完整 Cost Model 流程。"""

import sys
import types

# 绕过 pglast 依赖
fake = types.ModuleType("parser")
fake.parse_sql = lambda s: None
sys.modules["parser"] = fake

from collections import defaultdict

from config import Config
from cost_model import compute_decisions
from extractor import extract_field_accesses
from models import QueryStat, WriteStats
from scorer import aggregate, to_hotspot_fields


def main():
    # 模拟 pg_stat_statements 返回的 4 条规范化 SQL（字面量已变 $1/$2，依赖 /* jsonb:xxx */ hint）
    raw_stats = [
        (
            1001,
            "/* jsonb:customer.city */ SELECT * FROM orders WHERE info->'customer'->>'city'=$1",
            200, 400.0, 2.0,   # calls=200, total=400ms, mean=2.0ms
        ),
        (
            1002,
            "/* jsonb:payment.status */ SELECT * FROM orders WHERE info @> $1",
            120, 360.0, 3.0,    # calls=120, total=360ms, mean=3.0ms （@> 全表扫，较慢）
        ),
        (
            1003,
            "/* jsonb:customer.id */ SELECT info->'customer'->>'id' FROM orders",
            80, 120.0, 1.5,     # calls=80, total=120ms, mean=1.5ms
        ),
        (
            1004,
            "/* jsonb:customer.vip */ SELECT info#>>$1 FROM orders",
            20, 30.0, 1.5,      # calls=20, total=30ms, mean=1.5ms
        ),
    ]
    stats = [
        QueryStat(qid, q, calls, tot, mean, 0)
        for (qid, q, calls, tot, mean) in raw_stats
    ]
    stats_by_queryid = {s.queryid: s for s in stats}

    # 抽取 FieldAccess
    accesses_by_field = defaultdict(list)
    all_accesses = []
    for s in stats:
        for acc in extract_field_accesses(s.query, s.queryid):
            all_accesses.append(acc)
            accesses_by_field[(acc.table_name, acc.base_column, acc.field_path)].append(acc)

    # Hotspot 聚合
    groups = aggregate(all_accesses, stats_by_queryid)
    hotspots = to_hotspot_fields(groups)

    print("\n[Hotspots]")
    for h in hotspots:
        label = f"{h.table_name}.{h.base_column}.{h.field_path}"
        print(
            f"  {label:36s}  calls={h.total_calls:<6d}  "
            f"score={h.score:8.2f}  {h.status}"
        )

    # Mock 写统计（假设表级写频率 = 0.5 次/秒）
    write_stats_by_table = {
        "orders": WriteStats(
            table_name="orders",
            n_tup_ins=50_000, n_tup_upd=0, n_tup_del=0,
            row_count=10_000, elapsed_seconds=100_000.0,
            table_write_rate=0.5,
        )
    }

    # Mock 出现率：customer.city / payment.status / customer.id / customer.vip 都存在 → 1.0
    presence_by_field = {
        (h.table_name, h.base_column, h.field_path): 1.0 for h in hotspots
    }

    # Cost Model
    decisions = compute_decisions(
        hotspots=hotspots,
        accesses_by_field=accesses_by_field,
        stats_by_queryid=stats_by_queryid,
        write_stats_by_table=write_stats_by_table,
        presence_by_field=presence_by_field,
        cfg=Config.CostModel,
    )

    print("\n[Decisions]")
    for d in decisions:
        label = f"{d.table_name}.{d.base_column}.{d.field_path}"
        print(
            f"  {label:36s}  "
            f"α={d.alpha:.2f}  "
            f"saved={d.saved_cost:8.2f}ms  "
            f"maint={d.maintenance_cost:7.2f}ms  "
            f"net={d.net_benefit:+9.2f}  "
            f"→ {d.decision}"
        )
        print(f"      reason: {d.reason}")


if __name__ == "__main__":
    main()
