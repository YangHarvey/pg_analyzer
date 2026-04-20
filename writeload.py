"""从 pg_stat_user_tables 获取表级写入统计。

写频率 = (n_tup_ins + n_tup_upd + n_tup_del) / elapsed_seconds

elapsed_seconds 的起点取法（按优先级）：
  1. pg_stat_database.stats_reset（当前数据库统计上次重置时间）—— PG 标准列
  2. pg_postmaster_start_time()（数据库启动时间）—— 兜底，适用于从未 reset 过的库

注：pg_stat_user_tables 本身在 PostgreSQL 19 之前没有 stats_reset 列。
因此本实现用数据库级 stats_reset 作为采样窗口起点的近似，兼容现存 PG 版本。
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
                    NOW() - COALESCE(
                        (SELECT d.stats_reset
                           FROM pg_stat_database d
                          WHERE d.datname = current_database()),
                        pg_postmaster_start_time()
                    )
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
