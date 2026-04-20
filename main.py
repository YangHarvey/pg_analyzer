"""
入口：demo（造数 + workload + 分析）与 analyze（仅基于 pg_stat_statements 分析）。
"""

import argparse
from pathlib import Path
from typing import List

from collector import fetch_query_stats
from db import get_conn
from demo import (
    create_demo_table,
    insert_demo_data,
    reset_pg_stat,
    run_workload,
)
from extractor import extract_field_accesses
from models import HotspotField
from repo import save_hotspots
from scorer import aggregate, to_hotspot_fields


def _apply_schema(conn) -> None:
    """执行 schema.sql（扩展与结果表）。"""
    schema_path = Path(__file__).resolve().parent / "schema.sql"
    sql_text = schema_path.read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(sql_text)
    conn.commit()


def _print_hotspots(rows: List[HotspotField], topk: int) -> None:
    """打印热点字段排名。"""
    for h in rows[:topk]:
        label = f"{h.table_name}.{h.base_column}.{h.field_path}"
        print(
            f"{label:40s}  calls={h.total_calls:<6d}  "
            f"score={h.score:.4f}  {h.status}"
        )


def run_analyze(conn, topk: int) -> None:
    """拉取 pg_stat_statements，抽取 JSONB 路径，聚合得分并落库、打印。"""
    stats = fetch_query_stats(conn)
    stats_by = {s.queryid: s for s in stats}
    accesses = []
    for s in stats:
        accesses.extend(extract_field_accesses(s.query, s.queryid))
    groups = aggregate(accesses, stats_by)
    hotspots = to_hotspot_fields(groups)
    save_hotspots(conn, hotspots)
    _print_hotspots(hotspots, topk)


def cmd_demo(args: argparse.Namespace) -> None:
    """重置统计 → 建表 → 插数 → workload → 分析。"""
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
        description="PostgreSQL JSONB 热点字段分析原型（pg_stat_statements）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="重置统计并跑完整 demo（造数 + workload + 分析）")
    p_demo.add_argument(
        "--topk",
        type=int,
        default=10,
        help="输出前 K 条热点（默认 10）",
    )
    p_demo.set_defaults(func=cmd_demo)

    p_analyze = sub.add_parser("analyze", help="仅分析已有 pg_stat_statements")
    p_analyze.add_argument(
        "--topk",
        type=int,
        default=10,
        help="输出前 K 条热点（默认 10）",
    )
    p_analyze.set_defaults(func=cmd_analyze)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
