"""演示数据与模拟 workload：在无真实流量下生成 JSONB 数据并执行查询。"""

import json

from config import Config


def create_demo_table(conn):
    """创建 orders 演示表。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                info JSONB
            );
            """
        )
    conn.commit()


def insert_demo_data(conn):
    """插入 DEMO_ROW_COUNT 条固定结构的 JSONB 数据。"""
    payload = {
        "customer": {
            "id": "c123",
            "city": "Tokyo",
            "vip": True,
        },
        "items": [
            {"sku": "a1", "qty": 2},
            {"sku": "b2", "qty": 1},
        ],
        "payment": {
            "method": "card",
            "status": "paid",
        },
    }
    blob = json.dumps(payload)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE orders RESTART IDENTITY;")
        cur.execute(
            "INSERT INTO orders (info) SELECT %s::jsonb FROM generate_series(1, %s);",
            (blob, Config.DEMO_ROW_COUNT),
        )
    conn.commit()


def run_workload(conn):
    """按指定频次执行模拟 SELECT，使 pg_stat_statements 产生可区分的热点。"""
    # 注释会保留在 pg_stat_statements.query 中；字面量会被规范成 $n，故用注释标明路径。
    sqls = [
        (
            "/* jsonb:customer.city */ SELECT * FROM orders WHERE info->'customer'->>'city'='Tokyo';",
            200,
        ),
        # 与 city 查询若同为 info->$1->>$2 会在 pg_stat_statements 中合并；改用 @> 保持结构不同。
        (
            "/* jsonb:payment.status */ "
            "SELECT * FROM orders WHERE info @> '{\"payment\":{\"status\":\"paid\"}}';",
            120,
        ),
        (
            "/* jsonb:customer.id */ SELECT info->'customer'->>'id' FROM orders;",
            80,
        ),
        (
            "/* jsonb:customer.vip */ SELECT info#>>'{customer,vip}' FROM orders;",
            20,
        ),
    ]
    with conn.cursor() as cur:
        for sql, n in sqls:
            for _ in range(n):
                cur.execute(sql)
    conn.commit()


def reset_pg_stat(conn):
    """重置 pg_stat_statements 计数。"""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_stat_statements_reset();")
    conn.commit()
