"""将热点结果写入 hotspot_fields 表。"""

from typing import List

from models import HotspotField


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
