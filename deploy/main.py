"""
入口：demo（造数 + workload + 分析）与 analyze（仅基于 pg_stat_statements 分析）。

Analyze 流程：
  1. 拉取 pg_stat_statements → QueryStat 列表
  2. 从每条 SQL 提取 FieldAccess（含 has_containment）
  3. 聚合得到 HotspotField（写入 hotspot_fields 表）
  4. 对每张相关表拉取写统计；对每个字段估计出现率
  5. Cost Model 计算 FieldDecision（写入 field_decisions 表）
  6. 打印 Top-K hotspots 与 decisions
"""

import argparse
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

from collector import fetch_query_stats
from config import Config
from cost_model import compute_decisions
from db import get_conn
from demo import (
    create_demo_table,
    insert_demo_data,
    reset_pg_stat,
    run_workload,
)
from extractor import extract_field_accesses
from models import FieldAccess, FieldDecision, HotspotField, QueryStat, WriteStats
from presence import estimate_presence_rate
from repo import save_decisions, save_hotspots
from scorer import aggregate, to_hotspot_fields
from writeload import fetch_write_stats


FieldKey = Tuple[str, str, str]  # (table, base_column, field_path)


def _apply_schema(conn) -> None:
    """执行 schema.sql（扩展与结果表）。"""
    schema_path = Path(__file__).resolve().parent / "schema.sql"
    sql_text = schema_path.read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(sql_text)
    conn.commit()


def _print_hotspots(rows: List[HotspotField], topk: int) -> None:
    print("\n[Hotspots]")
    if not rows:
        print("  (空)")
        return
    for h in rows[:topk]:
        label = f"{h.table_name}.{h.base_column}.{h.field_path}"
        print(
            f"  {label:40s}  calls={h.total_calls:<6d}  "
            f"score={h.score:.4f}  {h.status}"
        )


def _print_decisions(rows: List[FieldDecision], topk: int) -> None:
    print("\n[Decisions]")
    if not rows:
        print("  (空)")
        return
    # 展示列宽
    for d in rows[:topk]:
        label = f"{d.table_name}.{d.base_column}.{d.field_path}"
        print(
            f"  {label:40s}  "
            f"α={d.alpha:.2f}  "
            f"saved={d.saved_cost:8.1f}ms  "
            f"maint={d.maintenance_cost:7.1f}ms  "
            f"net={d.net_benefit:+9.1f}  "
            f"→ {d.decision}"
        )
        print(f"      reason: {d.reason}")


def _group_accesses(
    stats: List[QueryStat],
) -> Tuple[List[FieldAccess], Dict[FieldKey, List[FieldAccess]]]:
    """从所有 SQL 抽取 FieldAccess，并按字段 key 分组。"""
    all_accesses: List[FieldAccess] = []
    grouped: Dict[FieldKey, List[FieldAccess]] = defaultdict(list)
    for s in stats:
        for acc in extract_field_accesses(s.query, s.queryid):
            all_accesses.append(acc)
            grouped[(acc.table_name, acc.base_column, acc.field_path)].append(acc)
    return all_accesses, grouped


def _collect_write_stats(
    conn, hotspots: List[HotspotField]
) -> Dict[str, WriteStats]:
    """对 hotspot 涉及的每张表拉取写统计（去重）。"""
    tables = {h.table_name for h in hotspots}
    out: Dict[str, WriteStats] = {}
    for t in tables:
        ws = fetch_write_stats(conn, t)
        if ws is not None:
            out[t] = ws
    return out


def _collect_presence(
    conn, hotspots: List[HotspotField]
) -> Dict[FieldKey, float]:
    """对每个 hotspot 字段估计出现率。"""
    out: Dict[FieldKey, float] = {}
    for h in hotspots:
        key = (h.table_name, h.base_column, h.field_path)
        if key in out:
            continue
        rate = estimate_presence_rate(
            conn, h.table_name, h.base_column, h.field_path
        )
        out[key] = rate
    return out


def run_analyze(conn, topk: int) -> None:
    """端到端分析：hotspot 识别 + Cost Model 决策。"""
    # 1. pg_stat_statements
    stats = fetch_query_stats(conn)
    stats_by_queryid = {s.queryid: s for s in stats}

    # 2. 抽取 FieldAccess
    _, accesses_by_field = _group_accesses(stats)

    # 3. Hotspot 聚合（复用已有逻辑）
    flat_accesses = [a for lst in accesses_by_field.values() for a in lst]
    groups = aggregate(flat_accesses, stats_by_queryid)
    hotspots = to_hotspot_fields(groups)
    save_hotspots(conn, hotspots)
    _print_hotspots(hotspots, topk)

    if not hotspots:
        print("\n[Cost Model] 无 hotspot，跳过决策。")
        return

    # 4. 写统计 + 出现率
    write_stats_by_table = _collect_write_stats(conn, hotspots)
    presence_by_field = _collect_presence(conn, hotspots)

    # 5. Cost Model
    decisions = compute_decisions(
        hotspots=hotspots,
        accesses_by_field=accesses_by_field,
        stats_by_queryid=stats_by_queryid,
        write_stats_by_table=write_stats_by_table,
        presence_by_field=presence_by_field,
        cfg=Config.CostModel,
    )
    save_decisions(conn, decisions)
    _print_decisions(decisions, topk)


def cmd_demo(args: argparse.Namespace) -> None:
    """重置统计 → 建表 → 插数 → workload → 分析（hotspot + Cost Model）。"""
    conn = get_conn()
    try:
        _apply_schema(conn)
        reset_pg_stat(conn)
        create_demo_table(conn)
        insert_demo_data(conn)
        run_workload(conn)
        run_analyze(conn, args.topk)
    finally:
        conn.close()


def cmd_analyze(args: argparse.Namespace) -> None:
    """仅根据当前 pg_stat_statements 做分析。"""
    conn = get_conn()
    try:
        _apply_schema(conn)
        run_analyze(conn, args.topk)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="PostgreSQL JSONB 热点字段分析原型（含 Cost Model）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="重置统计并跑完整 demo（造数 + workload + 分析）")
    p_demo.add_argument(
        "--topk",
        type=int,
        default=10,
        help="输出前 K 条 hotspot / decision（默认 10）",
    )
    p_demo.set_defaults(func=cmd_demo)

    p_analyze = sub.add_parser("analyze", help="仅分析已有 pg_stat_statements")
    p_analyze.add_argument(
        "--topk",
        type=int,
        default=10,
        help="输出前 K 条 hotspot / decision（默认 10）",
    )
    p_analyze.set_defaults(func=cmd_analyze)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
