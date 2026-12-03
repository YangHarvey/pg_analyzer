"""materials_bench_v3 workload。

数据由 benchmark/materials_bench_data_v3_gen.py 按 seed=0.42 生成。
demo 不重建、不 TRUNCATE 已有的 10,000,000 行表，只执行 workload SQL。
查询用 EXPLAIN (ANALYZE) 跑完，避免把大结果集拉回客户端，同时写入 pg_stat_statements。
"""

from pathlib import Path

_BENCH_DIR = Path(__file__).resolve().parent / "benchmark"
_WORKLOAD_PATH = _BENCH_DIR / "materials_bench_workload_selected.sql"
_SCHEMA_PATH = _BENCH_DIR / "materials_bench_schema_v3.sql"


def reset_pg_stat(conn):
    """重置 pg_stat_statements 计数。"""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_stat_statements_reset();")
    conn.commit()


def ensure_bench_table(conn) -> None:
    """表不存在时才执行 schema。已有表不 DROP，避免清掉现成的 10M 数据。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = 'materials_bench_v3'
            """
        )
        exists = cur.fetchone() is not None
    if exists:
        return
    sql_text = _SCHEMA_PATH.read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(sql_text)
    conn.commit()


def bench_row_count(conn) -> int:
    """用 pg_class.reltuples 判断表是否已灌数，避免在 workload 前再扫一遍 10M 行。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT reltuples::bigint
            FROM pg_class
            WHERE relname = 'materials_bench_v3'
            """
        )
        row = cur.fetchone()
    if row and row[0] and int(row[0]) > 0:
        return int(row[0])
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM materials_bench_v3;")
        row = cur.fetchone()
    return int(row[0]) if row else 0


def load_workload(path: Path = _WORKLOAD_PATH) -> list:
    """解析 workload 文件，返回 (label, sql) 列表。"""
    text = path.read_text(encoding="utf-8")
    queries = []
    label = ""
    buf = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") and "Q" in stripped and ":" in stripped:
            label = stripped.lstrip("-").strip()
            continue
        if stripped.startswith("--") or not stripped:
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmt = "\n".join(buf).strip()
            buf = []
            if stmt.endswith(";"):
                stmt = stmt[:-1].strip()
            if stmt:
                queries.append((label or f"Q{len(queries) + 1}", stmt))
                label = ""
    return queries


def run_workload(conn, repeats: int = 1):
    """执行 materials_bench_v3 的 22 条筛选查询。"""
    queries = load_workload()
    total = len(queries) * max(repeats, 1)
    print(f"  ✓ workload {len(queries)} 条 × {repeats} 次，共 {total} 次 EXPLAIN ANALYZE")
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '180s'")
        # track=all 时 EXPLAIN 会再记一条内层 SELECT，同一条查询会被算两次。
        cur.execute("SET pg_stat_statements.track = 'top'")
        conn.commit()
        for label, sql in queries:
            plan = []
            try:
                for _ in range(max(repeats, 1)):
                    cur.execute("EXPLAIN (ANALYZE, FORMAT TEXT) " + sql)
                    plan = cur.fetchall()
                conn.commit()
            except Exception as exc:
                conn.rollback()
                print(f"    {label}  FAILED: {exc}")
                continue
            timing = ""
            if plan:
                timing = plan[0][0]
                if "actual time=" in timing:
                    timing = timing[timing.find("actual time=") : timing.find("actual time=") + 48]
            print(f"    {label}  {timing}")
    print("  ✓ workload 执行完成")
