"""索引类型决策 + DDL 生成器。

根据字段类型和操作符推荐合适的索引类型，并生成可执行的 CREATE INDEX DDL 语句。
"""

from typing import Optional


# ======================== 索引类型决策 ========================

def recommend_index(field_type: str, operator: str) -> str:
    """根据字段类型和操作符推荐索引类型。

    规则：
      - 标量 + 等值/范围/模式匹配 → B-tree
      - 数组/JSONB 包含操作 → GIN
      - 空间类型 → GiST
      - 兜底 → B-tree
    """
    # 规范化
    op = operator.upper().strip() if operator else '='
    ft = field_type.lower().strip() if field_type else ''
    base_ft = ft.split('(')[0].strip()

    # 空间类型 → GiST（优先判断类型）
    if base_ft in ('geometry', 'geography', 'point', 'box', 'circle', 'polygon', 'path', 'line'):
        return 'gist'

    # 区间类型 → GiST range_ops（numrange / tsrange 等）
    if base_ft in (
        'numrange', 'int4range', 'int8range', 'daterange', 'tsrange', 'tstzrange',
    ) or base_ft.endswith('range'):
        return 'gist'

    # 时间列的范围过滤 → BRIN（数据按插入顺序相关时）
    if 'timestamp' in base_ft or base_ft in ('date', 'timestamptz'):
        if op in ('>', '<', '>=', '<=', 'BETWEEN'):
            return 'brin'
        return 'btree'

    # 数组/包含操作 → GIN（倒排索引）
    # @> 包含、&& 重叠、<@ 被包含、? 存在、ANY 元素存在
    if op in ('@>', '&&', '<@', '?', '?|', '?&', '@?', 'ANY'):
        return 'gin'

    # 数组类型字段无论什么操作符，用 GIN 更合适
    if ft.endswith('[]') or base_ft in ('jsonb', 'json', 'tsvector'):
        return 'gin'

    # 标量 + 等值/范围/模式匹配 → B-tree
    if op in ('=', '<', '>', '>=', '<=', 'BETWEEN', 'LIKE', 'ILIKE', 'IN', '<>', '!=', 'DESC', 'ASC'):
        return 'btree'

    # 兜底
    return 'btree'


# ======================== 写放大系数 ========================

W_AMP = {
    'btree': 1.0,
    'hash':  1.0,
    'gin':   4.0,
    'gist':  2.0,
    'brin':  0.1,
}


def get_write_amplification(index_type: str) -> float:
    """获取索引类型对应的写放大系数。"""
    return W_AMP.get(index_type, 1.0)


# ======================== DDL 生成器 ========================

def generate_column_ddl(
    table: str,
    column: str,
    index_type: str,
    operator: str = "",
    field_type: str = "",
) -> str:
    """为顶层列生成 CREATE INDEX。

    标量走 B-tree（LIKE 用 text_pattern_ops），数组 / JSONB 走 GIN，
    range 走 GiST，时间范围走 BRIN。
    """
    idx_name = f"idx_{table}_{column}"
    if len(idx_name) > 63:
        idx_name = idx_name[:63]

    op = operator.upper().strip() if operator else ""
    ft = field_type.lower().strip() if field_type else ""
    base_ft = ft.split("(")[0].strip()

    if base_ft in ("jsonb", "json"):
        ops = "jsonb_ops" if op in ("@?", "?", "?|", "?&") else "jsonb_path_ops"
        return f"CREATE INDEX {idx_name} ON {table} USING gin ({column} {ops});"
    if ft.endswith("[]") or index_type == "gin":
        return f"CREATE INDEX {idx_name} ON {table} USING gin ({column});"
    if index_type == "gist" or base_ft.endswith("range"):
        return f"CREATE INDEX {idx_name} ON {table} USING gist ({column});"
    if index_type == "brin":
        return f"CREATE INDEX {idx_name} ON {table} USING brin ({column});"
    if op == "LIKE":
        return f"CREATE INDEX {idx_name} ON {table} ({column} text_pattern_ops);"
    if op == "DESC" and index_type == "btree":
        return f"CREATE INDEX {idx_name} ON {table} ({column} DESC);"
    if index_type == "btree":
        return f"CREATE INDEX {idx_name} ON {table} ({column});"
    return f"CREATE INDEX {idx_name} ON {table} USING {index_type} ({column});"


def generate_ddl(table: str, base_column: str, field_path: str, index_type: str, operator: str = "") -> str:
    """将推荐结果转化为可执行的 CREATE INDEX 语句。

    生成的表达式形式：((<base_column>).<path>.<to>.<field>)

    Args:
        table: 表名
        base_column: 基础列名（如 info）
        field_path: 点号分隔路径（如 customer.city）
        index_type: 索引类型（btree/gin/gist/hash/brin）

    Returns:
        CREATE INDEX DDL 语句
    """
    # 构建表达式：((<col>).field.subfield)
    expr = f"(({base_column}).{field_path})"

    # 构建安全的索引名
    safe_path = field_path.replace('.', '_')
    safe_name = f"{base_column}_{safe_path}"
    idx_name = f"idx_{table}_{safe_name}"

    # 截断过长的索引名（PostgreSQL 限制 63 字节）
    if len(idx_name) > 63:
        idx_name = idx_name[:63]

    if index_type == 'btree':
        if operator.upper() == "LIKE":
            return f"CREATE INDEX {idx_name} ON {table} ({expr} text_pattern_ops);"
        return f"CREATE INDEX {idx_name} ON {table} ({expr});"
    else:
        return f"CREATE INDEX {idx_name} ON {table} USING {index_type} ({expr});"


def generate_ddl_jsonb(table: str, base_column: str, field_path: str, index_type: str) -> str:
    """为 JSONB 操作符访问路径生成索引 DDL。

    JSONB 路径使用不同的表达式语法。

    Args:
        table: 表名
        base_column: JSONB 列名（如 info）
        field_path: 点号分隔路径（如 customer.city）
        index_type: 索引类型

    Returns:
        CREATE INDEX DDL 语句
    """
    parts = field_path.split('.')

    if index_type == 'gin':
        # GIN 索引通常建在整个 JSONB 列或子路径上
        if len(parts) == 1:
            expr = f"({base_column}->'{parts[0]}')"
        else:
            # 取到倒数第二级用 ->，最后一级包含在 GIN 中
            nav = base_column
            for p in parts[:-1]:
                nav += f"->'{p}'"
            expr = f"({nav}->'{parts[-1]}')"
        safe_path = field_path.replace('.', '_')
        idx_name = f"idx_{table}_{base_column}_{safe_path}"
        if len(idx_name) > 63:
            idx_name = idx_name[:63]
        return f"CREATE INDEX {idx_name} ON {table} USING gin ({expr});"
    else:
        # B-tree / 其他索引：用 ->> 取 text，然后建 B-tree
        if len(parts) == 1:
            expr = f"({base_column}->>'{parts[0]}')"
        else:
            nav = base_column
            for p in parts[:-1]:
                nav += f"->'{p}'"
            expr = f"({nav}->>'{parts[-1]}')"
        safe_path = field_path.replace('.', '_')
        idx_name = f"idx_{table}_{base_column}_{safe_path}"
        if len(idx_name) > 63:
            idx_name = idx_name[:63]
        if index_type == 'btree':
            return f"CREATE INDEX {idx_name} ON {table} ({expr});"
        else:
            return f"CREATE INDEX {idx_name} ON {table} USING {index_type} ({expr});"
