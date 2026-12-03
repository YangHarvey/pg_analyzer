CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE TABLE IF NOT EXISTS query_field_stats (
    id SERIAL PRIMARY KEY,
    table_name TEXT,
    base_column TEXT,
    field_path TEXT,
    location TEXT,
    calls BIGINT,
    total_exec_time DOUBLE PRECISION,
    mean_exec_time DOUBLE PRECISION,
    score DOUBLE PRECISION,
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS hotspot_fields (
    id SERIAL PRIMARY KEY,
    table_name TEXT,
    base_column TEXT,
    field_path TEXT,
    total_calls BIGINT,
    total_exec_time DOUBLE PRECISION,
    avg_exec_time DOUBLE PRECISION,
    hotspot_score DOUBLE PRECISION,
    status TEXT,
    last_seen TIMESTAMP DEFAULT NOW()
);

-- Cost Model 决策结果（含索引推荐）
CREATE TABLE IF NOT EXISTS field_decisions (
    id SERIAL PRIMARY KEY,
    table_name TEXT,
    base_column TEXT,
    field_path TEXT,

    -- 输入量
    total_calls BIGINT,
    avg_exec_time_ms DOUBLE PRECISION,
    write_rate DOUBLE PRECISION,
    presence_rate DOUBLE PRECISION,
    row_count BIGINT,

    -- 模型中间值
    alpha DOUBLE PRECISION,
    saved_cost DOUBLE PRECISION,
    maintenance_cost DOUBLE PRECISION,
    net_benefit DOUBLE PRECISION,

    -- 输出
    decision TEXT,              -- "create_index" / "skip"
    reason TEXT,

    -- 索引推荐
    index_type TEXT,            -- btree / gin / gist / hash / brin
    operator TEXT,             -- 主要操作符
    field_type TEXT,           -- 字段静态类型
    ddl TEXT,                  -- CREATE INDEX DDL 语句

    decided_at TIMESTAMP DEFAULT NOW()
);
