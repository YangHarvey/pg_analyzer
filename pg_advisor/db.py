"""PostgreSQL 连接管理。"""

from typing import Optional

import psycopg2

from .config import Config


def get_conn(dsn: Optional[str] = None):
    """创建到 PostgreSQL 的数据库连接（优先使用 dsn 参数或环境变量 PG_DSN）。"""
    return psycopg2.connect(Config.get_dsn(dsn))
