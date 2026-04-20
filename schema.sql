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
