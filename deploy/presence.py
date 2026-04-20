"""估计 JSONB 字段在现有数据中的出现率。

- 小表（行数 < SMALL_TABLE_THRESHOLD）：全表扫描，得到精确值
- 大表：TABLESAMPLE SYSTEM (PRESENCE_SAMPLE_PERCENT) 采样估计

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


def estimate_presence_rate(
    conn,
    table_name: str,
    base_column: str,
    field_path: str,
) -> float:
    """返回字段在 JSONB 中的出现比率（0.0 ~ 1.0）。"""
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
        # 大表采样：TABLESAMPLE SYSTEM 不支持通过参数传 percent，只能用 literal 拼接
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
            # 表/列不存在、JSONB 列类型不匹配等，视为出现率 0
            conn.rollback()
            return 0.0

    if result is None or result[0] is None:
        return 0.0
    return float(result[0])
