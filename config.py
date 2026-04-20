"""全局配置：数据库连接与热点判定阈值。"""


class Config:
    PG_DSN = "dbname=postgres user=postgres password=yangshiming host=localhost port=5432"
    DEMO_ROW_COUNT = 10000
    POLL_INTERVAL = 60
    HOT_THRESHOLD = 1000
    MIN_CALLS = 10
