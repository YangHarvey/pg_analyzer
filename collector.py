"""从 pg_stat_statements 拉取 SELECT 统计。"""

from typing import List

from models import QueryStat


def fetch_query_stats(conn) -> List[QueryStat]:
    sql = """
        SELECT queryid, query, calls, total_exec_time, mean_exec_time, rows
        FROM pg_stat_statements
        WHERE query ILIKE 'select%'
           OR query ~* '^[[:space:]]*/\\*.*\\*/[[:space:]]*select'
           OR query ILIKE 'explain%select%'
        ORDER BY total_exec_time DESC;
    """
    out: List[QueryStat] = []
    with conn.cursor() as cur:
        cur.execute(sql)
        for row in cur.fetchall():
            out.append(
                QueryStat(
                    queryid=int(row[0]) if row[0] is not None else 0,
                    query=row[1] or "",
                    calls=int(row[2] or 0),
                    total_exec_time=float(row[3] or 0),
                    mean_exec_time=float(row[4] or 0),
                    rows=int(row[5] or 0),
                )
            )
    return out
