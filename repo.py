"""将热点结果与 Cost Model 决策结果写入数据库。"""

from typing import List

from models import FieldDecision, HotspotField


def save_hotspots(conn, hotspots: List[HotspotField]) -> None:
    """覆盖写入热点排名（每次分析前清空再插入）。"""
    with conn.cursor() as cur:
        cur.execute("TRUNCATE hotspot_fields;")
        for h in hotspots:
            cur.execute(
                """
                INSERT INTO hotspot_fields (
                    table_name, base_column, field_path,
                    total_calls, total_exec_time, avg_exec_time,
                    hotspot_score, status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                """,
                (
                    h.table_name,
                    h.base_column,
                    h.field_path,
                    h.total_calls,
                    h.total_exec_time,
                    h.avg_exec_time,
                    h.score,
                    h.status,
                ),
            )
    conn.commit()


def save_decisions(conn, decisions: List[FieldDecision]) -> None:
    """覆盖写入 Cost Model 决策结果（含索引推荐信息）。"""
    with conn.cursor() as cur:
        cur.execute("TRUNCATE field_decisions;")
        for d in decisions:
            cur.execute(
                """
                INSERT INTO field_decisions (
                    table_name, base_column, field_path,
                    total_calls, avg_exec_time_ms,
                    write_rate, presence_rate, row_count,
                    alpha, saved_cost, maintenance_cost, net_benefit,
                    decision, reason,
                    index_type, operator, field_type, ddl
                ) VALUES (
                    %s, %s, %s,
                    %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s
                );
                """,
                (
                    d.table_name, d.base_column, d.field_path,
                    d.total_calls, d.avg_exec_time_ms,
                    d.write_rate, d.presence_rate, d.row_count,
                    d.alpha, d.saved_cost, d.maintenance_cost, d.net_benefit,
                    d.decision, d.reason,
                    d.index_type, d.operator, d.field_type, d.ddl,
                ),
            )
    conn.commit()
