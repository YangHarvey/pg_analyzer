"""从 pg_stat_user_tables 获取表级写入统计。

写频率 = (n_tup_ins + n_tup_upd + n_tup_del) / elapsed_seconds

elapsed_seconds 取 stats_reset 之后的时长；若 stats_reset 为 NULL（从未重置），
则用 pg_postmaster_start_time() 作为兜底起点。
"""

from typing import Optional

from models import WriteStats


def fetch_write_stats(conn, table_name: str) -> Optional[WriteStats]:
    """获取指定表的写入统计。表不存在时返回 None。"""
    sql = """
        SELECT
            s.n_tup_ins,
            s.n_tup_upd,
            s.n_tup_del,
            s.n_live_tup,
            EXTRACT(
                EPOCH FROM (
                    NOW() - COALESCE(s.stats_reset, pg_postmaster_start_time())
                )
            ) AS elapsed_seconds
        FROM pg_stat_user_tables s
        WHERE s.relname = %s
        LIMIT 1;
    """
    with conn.cursor() as cur:
        cur.execute(sql, (table_name,))
        row = cur.fetchone()
    if row is None:
        return None

    n_ins = int(row[0] or 0)
    n_upd = int(row[1] or 0)
    n_del = int(row[2] or 0)
    row_count = int(row[3] or 0)
    elapsed = float(row[4] or 0.0)

    total_writes = n_ins + n_upd + n_del
    # 避免除零：若采样窗口过短，写频率记为 0
    rate = (total_writes / elapsed) if elapsed > 0 else 0.0

    return WriteStats(
        table_name=table_name,
        n_tup_ins=n_ins,
        n_tup_upd=n_upd,
        n_tup_del=n_del,
        row_count=row_count,
        elapsed_seconds=elapsed,
        table_write_rate=rate,
    )
