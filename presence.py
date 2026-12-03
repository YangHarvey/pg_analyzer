"""估计字段在数据中的出现率。

改造后的逻辑：
- 复合类型字段一定存在，presence_rate = 1 - null_frac（从 pg_stats 获取）
- JSONB 字段保留采样逻辑作为兜底
- 优先使用 pg_stats 中的统计信息，减少采样开销

表名与列名使用 psycopg2.sql.Identifier 做安全 quoting，避免注入风险。
"""

from typing import Optional

from psycopg2 import sql

from config import Config


def _field_path_to_jsonpath(field_path: str) -> str:
    """将 dot 路径转为 JSON path，供 jsonb_path_exists 使用。

    例：'customer.city' → '$.customer.city'
    """
    parts = [p for p in field_path.split(".") if p]
    if not parts:
        return "$"
    return "$." + ".".join(parts)


def _get_row_count(conn, table_name: str) -> int:
    """用 n_live_tup 近似行数（比 COUNT(*) 快得多，且足够判断大小）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT n_live_tup
            FROM pg_stat_user_tables
            WHERE relname = %s
            LIMIT 1;
            """,
            (table_name,),
        )
        row = cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _get_null_frac_from_pg_stats(conn, table_name: str, column_name: str) -> Optional[float]:
    """从 pg_stats 获取列的 null_frac。

    适用于复合类型的顶层列——复合类型字段一定存在（non-null 就有所有子字段），
    因此 presence_rate = 1 - null_frac。
    """
    with conn.cursor() as cur:
        try:
            cur.execute(
                """
                SELECT null_frac
                FROM pg_stats
                WHERE tablename = %s AND attname = %s
                LIMIT 1;
                """,
                (table_name, column_name),
            )
            row = cur.fetchone()
        except Exception:
            conn.rollback()
            return None
    if row is None or row[0] is None:
        return None
    return float(row[0])


def estimate_presence_rate(
    conn,
    table_name: str,
    base_column: str,
    field_path: str,
) -> float:
    """返回字段在数据中的出现比率（0.0 ~ 1.0）。

    策略：
    1. 优先从 pg_stats 获取基础列的 null_frac → presence = 1 - null_frac
       （复合类型字段只要列非 NULL，子字段就一定存在）
    2. 如果 pg_stats 没数据，回退到 JSONB 采样逻辑
    """
    # 策略 1：pg_stats（适合复合类型，也适合 JSONB 列）
    null_frac = _get_null_frac_from_pg_stats(conn, table_name, base_column)
    if null_frac is not None:
        return 1.0 - null_frac

    # 策略 2：JSONB 采样（兜底）
    return _estimate_presence_by_jsonb_sampling(conn, table_name, base_column, field_path)


def _estimate_presence_by_jsonb_sampling(
    conn,
    table_name: str,
    base_column: str,
    field_path: str,
) -> float:
    """通过 jsonb_path_exists 采样估计 JSONB 字段出现率（原有逻辑，作为兜底）。"""
    json_path = _field_path_to_jsonpath(field_path)
    row_count = _get_row_count(conn, table_name)

    small_table = row_count < Config.CostModel.SMALL_TABLE_THRESHOLD
    sample_pct = Config.CostModel.PRESENCE_SAMPLE_PERCENT

    ident_table = sql.Identifier(table_name)
    ident_col = sql.Identifier(base_column)

    if small_table:
        # 全表精确统计
        query = sql.SQL(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE jsonb_path_exists({col}, %s::jsonpath)
                ) * 1.0
                / NULLIF(COUNT(*), 0)
            FROM {tbl};
            """
        ).format(tbl=ident_table, col=ident_col)
        params = (json_path,)
    else:
        # 大表采样
        query = sql.SQL(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE jsonb_path_exists({col}, %s::jsonpath)
                ) * 1.0
                / NULLIF(COUNT(*), 0)
            FROM {tbl} TABLESAMPLE SYSTEM ({pct});
            """
        ).format(
            tbl=ident_table,
            col=ident_col,
            pct=sql.Literal(sample_pct),
        )
        params = (json_path,)

    with conn.cursor() as cur:
        try:
            cur.execute(query, params)
            result = cur.fetchone()
        except Exception:
            # 表/列不存在、类型不匹配等，视为出现率 0
            conn.rollback()
            return 0.0

    if result is None or result[0] is None:
        return 0.0
    return float(result[0])
