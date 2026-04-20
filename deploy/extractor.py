"""从 SQL 中提取 JSONB 字段访问路径（AST + 正则混合，覆盖 demo 场景）。"""

import re
from typing import List, Optional, Set, Tuple

from models import FieldAccess
from parser import parse_sql


# 匹配 col->'a' / col->>'b' / col#>'{...}' / col#>>'{...}' 链（从列名开始）
_JSONB_CHAIN = re.compile(
    r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*"
    r"((?:\s*->\s*'[^']+'|\s*->>\s*'[^']+'|\s*#>>\s*'\{[^}]+\}'|\s*#>\s*'\{[^}]+\}')+)",
    re.IGNORECASE | re.DOTALL,
)

# pg_stat_statements 会把字面量规范成 $1/$2，路径需靠注释提示：/* jsonb:customer.city */
_JSONB_COMMENT_HINT = re.compile(r"/\*\s*jsonb:([\w.]+)\s*\*/", re.IGNORECASE)

# jsonb_extract_path_text(col, 'a', 'b', ...)
_JSONB_EXTRACT = re.compile(
    r"jsonb_extract_path_text\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*,\s*((?:'[^']+'\s*,\s*)+'[^']+')\s*\)",
    re.IGNORECASE,
)

# containment 运算符 @>（JSONB 包含匹配）
_CONTAINMENT_OP = re.compile(r"@>")


def _has_containment(sql: str) -> bool:
    """SQL 是否包含 @> 运算符。用于 α 估计分层。"""
    return bool(_CONTAINMENT_OP.search(sql))


def _parse_chain_to_path(chain: str) -> Optional[str]:
    """将 -> / ->> / #>> / #> 链转为 dot 路径，如 customer.city。"""
    parts: List[str] = []
    s = chain.strip()
    i = 0
    while i < len(s):
        while i < len(s) and s[i].isspace():
            i += 1
        if i >= len(s):
            break
        # 必须先匹配 ->> 再匹配 ->，避免歧义
        if i + 3 <= len(s) and s[i : i + 3] == "->>":
            i += 3
            while i < len(s) and s[i].isspace():
                i += 1
            if i < len(s) and s[i] == "'":
                j = s.find("'", i + 1)
                if j == -1:
                    return None
                parts.append(s[i + 1 : j])
                i = j + 1
            continue
        if i + 2 <= len(s) and s[i : i + 2] == "->":
            i += 2
            while i < len(s) and s[i].isspace():
                i += 1
            if i < len(s) and s[i] == "'":
                j = s.find("'", i + 1)
                if j == -1:
                    return None
                parts.append(s[i + 1 : j])
                i = j + 1
            continue
        if s[i : i + 3] == "#>>":
            i += 3
            while i < len(s) and s[i].isspace():
                i += 1
            if i < len(s) and s[i] == "'":
                j = s.find("'", i + 1)
                if j == -1:
                    return None
                inner = s[i + 1 : j]
                i = j + 1
                inner = inner.strip()
                if inner.startswith("{") and inner.endswith("}"):
                    inner = inner[1:-1]
                for seg in inner.split(","):
                    seg = seg.strip().strip('"')
                    if seg:
                        parts.append(seg)
            continue
        if s[i : i + 2] == "#>":
            i += 2
            while i < len(s) and s[i].isspace():
                i += 1
            if i < len(s) and s[i] == "'":
                j = s.find("'", i + 1)
                if j == -1:
                    return None
                inner = s[i + 1 : j]
                i = j + 1
                inner = inner.strip()
                if inner.startswith("{") and inner.endswith("}"):
                    inner = inner[1:-1]
                for seg in inner.split(","):
                    seg = seg.strip().strip('"')
                    if seg:
                        parts.append(seg)
            continue
        i += 1
    if not parts:
        return None
    return ".".join(parts)


def _extract_path_from_extract_args(args_blob: str) -> Optional[str]:
    """从 'a', 'b', 'c' 参数列表解析路径。"""
    keys = re.findall(r"'([^']*)'", args_blob)
    if not keys:
        return None
    return ".".join(keys)


def _main_from_pos(sql: str) -> int:
    """主查询中 FROM 关键字位置（简化：第一个非引号内的 FROM）。"""
    upper = sql.upper()
    i = 0
    in_quote = False
    while i < len(sql):
        c = sql[i]
        if c == "'" and (i == 0 or sql[i - 1] != "\\"):
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote and upper[i : i + 4] == "FROM" and (
            i + 4 >= len(sql) or not sql[i + 4].isalnum() and sql[i + 4] != "_"
        ):
            return i
        i += 1
    return -1


def _main_where_pos(sql: str, from_pos: int) -> int:
    """FROM 之后的第一个 WHERE 位置。"""
    if from_pos < 0:
        return -1
    upper = sql.upper()
    i = from_pos + 4
    in_quote = False
    while i < len(sql):
        c = sql[i]
        if c == "'" and (i == 0 or sql[i - 1] != "\\"):
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote and upper[i : i + 5] == "WHERE" and (
            i + 5 >= len(sql) or not (sql[i + 5].isalnum() or sql[i + 5] == "_")
        ):
            return i
        i += 1
    return -1


def _location_for_span(sql: str, match_start: int) -> str:
    """根据主查询结构判断访问出现在 SELECT 列表还是 WHERE。"""
    fp = _main_from_pos(sql)
    wp = _main_where_pos(sql, fp)
    if wp >= 0 and match_start >= wp:
        return "WHERE"
    if fp >= 0 and match_start < fp:
        return "SELECT"
    return "OTHER"


def _base_column_from_sql(sql: str) -> str:
    """从 info-> / info#>> 等形式中取出 JSONB 列名（兼容规范化后的 $n）。"""
    m = re.search(
        r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:->|#>>|#>|->>)",
        sql,
        re.IGNORECASE,
    )
    return m.group(1).lower() if m else "info"


def _location_hint_sql(sql: str) -> str:
    """有 WHERE 则视为过滤条件上的访问，否则为 SELECT 列表。"""
    return "WHERE" if re.search(r"\bWHERE\b", sql, re.IGNORECASE) else "SELECT"


def _default_table_name(sql: str) -> str:
    """从 FROM orders / FROM public.orders 取表名（demo 单表）。"""
    fp = _main_from_pos(sql)
    if fp < 0:
        return "orders"
    rest = sql[fp + 4 :].lstrip()
    # FROM 后第一个标识符
    m = re.match(r"([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*\.\s*([a-zA-Z_][a-zA-Z0-9_]*))?", rest)
    if not m:
        return "orders"
    if m.group(2):
        return m.group(2).lower()
    return m.group(1).lower()


def extract_field_accesses(sql: str, queryid: int = 0) -> List[FieldAccess]:
    """
    提取 JSONB 字段访问，统一为 table / base_column / dot 路径。
    支持：->、->>、#>、#>>、jsonb_extract_path_text(...)。
    同时识别 @> 运算符（写入 has_containment），用于 Cost Model 的 α 估计。
    """
    try:
        parse_sql(sql)
    except Exception:
        pass

    has_ct = _has_containment(sql)
    table_name = _default_table_name(sql)
    seen: Set[Tuple[str, str, str]] = set()
    out: List[FieldAccess] = []

    # 优先：块注释中的路径（应对 pg_stat_statements 中字面量被规范为 $1、$2 的情况）
    hint = _JSONB_COMMENT_HINT.search(sql)
    if hint:
        path = hint.group(1)
        base_col = _base_column_from_sql(sql)
        # containment 场景下 info 列通常不会出现在 -> 链中，这里用更宽松的兜底
        if base_col == "info" and not re.search(
            r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:->|#>>|#>|->>)", sql
        ):
            # SQL 中没有 -> 链（纯 @> 场景），强行用 "info" 作为 base_column
            base_col = "info"
        loc = _location_hint_sql(sql)
        key = (base_col.lower(), path.lower(), loc)
        if key not in seen:
            seen.add(key)
            out.append(
                FieldAccess(
                    queryid=queryid,
                    table_name=table_name,
                    base_column=base_col,
                    field_path=path,
                    location=loc,
                    has_containment=has_ct,
                )
            )
        return out

    for m in _JSONB_CHAIN.finditer(sql):
        base = m.group(1)
        chain = m.group(2)
        path = _parse_chain_to_path(chain)
        if not path:
            continue
        loc = _location_for_span(sql, m.start())
        key = (base.lower(), path.lower(), loc)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            FieldAccess(
                queryid=queryid,
                table_name=table_name,
                base_column=base,
                field_path=path,
                location=loc,
                has_containment=has_ct,
            )
        )

    for m in _JSONB_EXTRACT.finditer(sql):
        base = m.group(1)
        args = m.group(2)
        path = _extract_path_from_extract_args(args)
        if not path:
            continue
        loc = _location_for_span(sql, m.start())
        key = (base.lower(), path.lower(), loc)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            FieldAccess(
                queryid=queryid,
                table_name=table_name,
                base_column=base,
                field_path=path,
                location=loc,
                has_containment=has_ct,
            )
        )

    return out
