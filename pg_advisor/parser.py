"""SQL 解析：封装 pglast，供 extractor 使用。"""

from pglast import parse_sql as _pglast_parse_sql


def parse_sql(sql: str):
    """解析 SQL 为 AST（pglast 根语句列表）。"""
    return _pglast_parse_sql(sql)
