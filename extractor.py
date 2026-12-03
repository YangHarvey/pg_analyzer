"""从 SQL 中提取 JSONB 字段访问路径和复合类型点号访问路径。

支持：
  - JSONB 操作符语法：info->'x'->>'y'
  - 复合类型点号语法：(col).field.subfield
  - 操作符提取：=, >, <, >=, <=, LIKE, IN, @>, &&, <@, ?, ?|, ?&, BETWEEN
"""

import re
from typing import Dict, List, Optional, Set, Tuple

from pglast import ast as pg_ast
from pglast import enums as pg_enums
from pglast.stream import RawStream

from catalog import resolve_field_type
from models import FieldAccess, Predicate, TableStats, WorkloadQuery
from parser import parse_sql


# ======================== JSONB 操作符链匹配 ========================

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

# ======================== 复合类型点号访问匹配 ========================

# 匹配 (col).field.subfield 或 ((col).field).subfield 形式
# 例如：(info).customer.city, ((info).payment).status
_COMPOSITE_ACCESS = re.compile(
    r"\(\s*\(?([a-zA-Z_][a-zA-Z0-9_]*)\)?\s*\)"   # (col) 或 ((col))
    r"((?:\.[a-zA-Z_][a-zA-Z0-9_]*)+)",             # .field.subfield...
    re.IGNORECASE,
)

# ======================== 操作符匹配 ========================

# 在提取到字段路径之后，尝试匹配紧随其后的操作符
_OPERATORS = [
    # 多字符操作符优先匹配
    ('@>', '@>'),
    ('&&', '&&'),
    ('<@', '<@'),
    ('?|', '?|'),
    ('?&', '?&'),
    ('?', '?'),
    ('>=', '>='),
    ('<=', '<='),
    ('<>', '<>'),
    ('!=', '!='),
    ('>', '>'),
    ('<', '<'),
    ('=', '='),
]

# 后面跟随的关键字操作符（rest 已经 lstrip 过，所以不需要前导 \s+）
_KEYWORD_OPERATORS = re.compile(
    r'(LIKE|ILIKE|IN|BETWEEN|IS\s+NOT\s+NULL|IS\s+NULL|SIMILAR\s+TO)\b',
    re.IGNORECASE,
)

# 匹配 = ANY(...) 模式 — 数组元素存在性查询
_ANY_OPERATOR = re.compile(r'=\s*ANY\s*\(', re.IGNORECASE)


def _extract_operator_after(sql: str, end_pos: int) -> str:
    """从 sql[end_pos:] 处提取紧随字段表达式之后的操作符。"""
    rest = sql[end_pos:].lstrip()
    # 先尝试 = ANY(...) 模式 — 数组元素存在性查询
    m_any = _ANY_OPERATOR.match(rest)
    if m_any:
        return 'ANY'
    # 先尝试符号操作符
    for op_str, op_name in _OPERATORS:
        if rest.startswith(op_str):
            return op_name
    # 再尝试关键字操作符
    m = _KEYWORD_OPERATORS.match(rest)
    if m:
        kw = m.group(1).upper()
        # 规范化
        if 'LIKE' in kw:
            return 'LIKE'
        if kw == 'IN':
            return 'IN'
        if kw == 'BETWEEN':
            return 'BETWEEN'
        return kw
    return '='  # 默认


def _extract_operator_context(sql: str, match_start: int) -> str:
    """尝试从整个 SQL 上下文中推断字段的操作符。

    对于出现在 WHERE 子句中的字段，可能操作符在字段前面（如 col @> ...）。
    """
    # 检查此位置之前是否有 @> 操作符（针对 info @> '...' 场景）
    before = sql[:match_start].rstrip()
    if before.endswith('@>'):
        return '@>'
    # 检查位置之前是否有 LIKE / IN 等关键字
    before_upper = before.upper()
    for kw in ['LIKE', 'ILIKE', 'IN', 'BETWEEN']:
        if before_upper.endswith(kw):
            return kw
    return '='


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


_SQL_KEYWORDS = {
    "select", "from", "where", "and", "or", "not", "on", "join", "group", "order",
    "by", "limit", "asc", "desc", "as", "in", "is", "null", "true", "false",
    "between", "like", "ilike", "array", "timestamp", "date", "interval", "cast",
    "numeric", "text", "jsonb", "int", "integer", "bigint", "exists", "case",
    "when", "then", "else", "end", "distinct", "having", "union", "all", "any",
    "some", "offset", "fetch", "only", "inner", "left", "right", "full", "cross",
    "using", "natural", "with", "recursive", "filter", "over", "partition",
    "rows", "range", "groups", "unbounded", "preceding", "following", "current",
    "row", "lateral", "table", "into", "values", "set", "update", "insert",
    "delete", "create", "index", "primary", "key", "foreign", "references",
    "constraint", "check", "default", "unique", "nulls", "first", "last",
    "explain", "analyze", "format", "buffers", "verbose", "costs", "timing",
    "summary", "settings", "count", "sum", "avg", "min", "max", "date_trunc",
    "numrange", "tsrange", "lower", "upper",
}

# 列名后紧跟的谓词操作符。点号前缀（复合字段）不匹配，避免和 (col).field 重复。
_COLUMN_PREDICATE = re.compile(
    r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]*)\s*(@\?|@>|&&|<@|>=|<=|<>|!=|LIKE|ILIKE|BETWEEN|>|<|=)",
    re.IGNORECASE,
)

_ORDER_BY_COLUMN = re.compile(
    r"\bORDER\s+BY\s+([A-Za-z_][A-Za-z0-9_]*)\s*(ASC|DESC)?",
    re.IGNORECASE,
)

_CONTAINMENT_OPS = {"@>", "&&", "<@", "@?", "?", "?|", "?&"}


def _infer_operator_from_containment(sql: str) -> str:
    """当 SQL 包含 @> 操作符时，返回 @>。"""
    if _has_containment(sql):
        return '@>'
    return '='


def extract_field_accesses(sql: str, queryid: int = 0) -> List[FieldAccess]:
    """
    提取 JSONB 字段访问和复合类型字段访问，统一为 table / base_column / dot 路径。
    支持：->、->>、#>、#>>、jsonb_extract_path_text(...)、(col).field.subfield。
    同时识别 @> 运算符（写入 has_containment），用于 Cost Model 的 α 估计。
    提取操作符类型，用于索引类型决策。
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
            base_col = "info"
        loc = _location_hint_sql(sql)
        operator = _infer_operator_from_containment(sql) if has_ct else '='
        # 尝试更精确地提取操作符
        if not has_ct:
            # 在 WHERE 后查找常见操作符
            where_match = re.search(r'\bWHERE\b', sql, re.IGNORECASE)
            if where_match:
                after_where = sql[where_match.end():]
                for op_str, op_name in _OPERATORS:
                    if op_str in after_where:
                        operator = op_name
                        break
                kw_m = _KEYWORD_OPERATORS.search(after_where)
                if kw_m:
                    kw = kw_m.group(1).upper()
                    if 'LIKE' in kw:
                        operator = 'LIKE'
                    elif kw == 'IN':
                        operator = 'IN'
                    elif kw == 'BETWEEN':
                        operator = 'BETWEEN'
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
                    operator=operator,
                )
            )
        return out

    # JSONB 操作符链
    for m in _JSONB_CHAIN.finditer(sql):
        base = m.group(1)
        chain = m.group(2)
        path = _parse_chain_to_path(chain)
        if not path:
            continue
        loc = _location_for_span(sql, m.start())
        operator = _extract_operator_after(sql, m.end())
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
                operator=operator,
            )
        )

    # jsonb_extract_path_text(...)
    for m in _JSONB_EXTRACT.finditer(sql):
        base = m.group(1)
        args = m.group(2)
        path = _extract_path_from_extract_args(args)
        if not path:
            continue
        loc = _location_for_span(sql, m.start())
        operator = _extract_operator_after(sql, m.end())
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
                operator=operator,
            )
        )

    # 复合类型点号访问：(col).field.subfield
    for m in _COMPOSITE_ACCESS.finditer(sql):
        base = m.group(1)
        dot_chain = m.group(2)  # .field.subfield
        # 去掉开头的 '.'
        path = dot_chain.lstrip('.')
        if not path:
            continue
        loc = _location_for_span(sql, m.start())
        operator = _extract_operator_after(sql, m.end())
        # 检测反向 ANY 模式：... = ANY((col).field)
        # 此时字段出现在 ANY() 内部，操作符应为 ANY
        # 注意：正则匹配包含了开头的 '('，所以 before 不含这个 '('
        before_match = sql[:m.start()].rstrip()
        if before_match.upper().endswith('ANY') or before_match.upper().endswith('ANY('):
            operator = 'ANY'
        elif re.search(r'=\s*ANY\s*\(?$', before_match, re.IGNORECASE):
            operator = 'ANY'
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
                has_containment=operator in _CONTAINMENT_OPS,
                operator=operator,
            )
        )

    # 顶层列谓词：标量 / 数组 / range / jsonb 列（materials_bench_v3 workload）
    for m in _COLUMN_PREDICATE.finditer(sql):
        col = m.group(1)
        if col.lower() in _SQL_KEYWORDS:
            continue
        op = m.group(2).upper()
        if op == "ILIKE":
            op = "LIKE"
        loc = _location_for_span(sql, m.start())
        if loc not in ("WHERE", "ORDER"):
            # 谓词只可能出现在 WHERE；位置判断失败时仍保留
            loc = "WHERE"
        key = (col.lower(), "", loc)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            FieldAccess(
                queryid=queryid,
                table_name=table_name,
                base_column=col,
                field_path="",
                location=loc,
                has_containment=op in _CONTAINMENT_OPS,
                operator=op,
            )
        )

    for m in _ORDER_BY_COLUMN.finditer(sql):
        col = m.group(1)
        if col.lower() in _SQL_KEYWORDS:
            continue
        direction = (m.group(2) or "ASC").upper()
        key = (col.lower(), "", "ORDER")
        where_key = (col.lower(), "", "WHERE")
        if where_key in seen:
            if direction == "DESC":
                for acc in out:
                    if (
                        acc.base_column.lower() == col.lower()
                        and acc.field_path == ""
                        and acc.location == "WHERE"
                    ):
                        acc.operator = "DESC"
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(
            FieldAccess(
                queryid=queryid,
                table_name=table_name,
                base_column=col,
                field_path="",
                location="ORDER",
                has_containment=False,
                operator=direction,
            )
        )

    return out


# ============================================================
# Phase 1: 基于 pglast AST 的结构化谓词提取（对齐专利步骤 1）
# ============================================================

_RANGE_CONSTRUCTORS = {
    "numrange", "int4range", "int8range", "daterange", "tsrange", "tstzrange",
    "nummultirange", "int4multirange", "int8multirange",
}

_JSONB_NAV_OPS = {"->", "->>", "#>", "#>>"}

_FLIP_OP = {
    "=": "=",
    "<>": "<>",
    "!=": "!=",
    "<": ">",
    "<=": ">=",
    ">": "<",
    ">=": "<=",
    "@>": "<@",
    "<@": "@>",
    "&&": "&&",
}


def _ast_str(node) -> str:
    """将 pglast String 节点或字符串转为 Python str。"""
    if isinstance(node, pg_ast.String):
        return node.sval
    return str(node)


def _node_to_sql(node) -> str:
    """将 AST 子节点反序列化为 SQL 表达式文本。"""
    try:
        return RawStream()(node).strip()
    except Exception:
        return ""


def _extract_const_value(node) -> Optional[str]:
    """从常量/类型强转节点中提取字面量文本。"""
    if node is None:
        return None
    if isinstance(node, pg_ast.TypeCast):
        return _extract_const_value(node.arg)
    if isinstance(node, pg_ast.A_Const):
        if node.isnull:
            return None
        val = node.val
        if isinstance(val, pg_ast.String):
            return val.sval
        if isinstance(val, pg_ast.Integer):
            return str(val.ival)
        if isinstance(val, pg_ast.Float):
            return str(val.fval)
        if isinstance(val, pg_ast.Boolean):
            return str(val.boolval).lower()
    return None


def _infer_rhs_type_hint(node) -> str:
    """无 catalog 时，根据右侧 AST 节点（TypeCast / ARRAY / numrange）推断类型提示。"""
    if node is None:
        return ""
    if isinstance(node, pg_ast.TypeCast):
        tname = node.typeName
        if tname and tname.names:
            base = _ast_str(tname.names[-1]).lower()
            if getattr(tname, "arrayBounds", None):
                return f"{base}[]"
            return base
    if isinstance(node, pg_ast.A_ArrayExpr):
        return "text[]"
    if isinstance(node, pg_ast.FuncCall) and node.funcname:
        fname = _ast_str(node.funcname[-1]).lower()
        if fname in _RANGE_CONSTRUCTORS:
            return fname
    return ""


def _collect_from_tables(
    from_clause,
    alias_map: Dict[str, str],
    tables: List[str],
    join_quals: List,
) -> None:
    """递归展开 FROM 子句，收集真实表名、别名映射和 JOIN ON 条件。"""
    if not from_clause:
        return
    items = from_clause if isinstance(from_clause, (list, tuple)) else [from_clause]
    for item in items:
        if isinstance(item, pg_ast.RangeVar):
            tname = (item.relname or "").lower()
            if tname:
                if tname not in tables:
                    tables.append(tname)
                alias_map[tname] = tname
                if item.alias and item.alias.aliasname:
                    alias_map[item.alias.aliasname.lower()] = tname
        elif isinstance(item, pg_ast.JoinExpr):
            _collect_from_tables(item.larg, alias_map, tables, join_quals)
            _collect_from_tables(item.rarg, alias_map, tables, join_quals)
            if item.quals is not None:
                join_quals.append(item.quals)


def _strip_alias_from_expr(expr_sql: str, alias_map: Dict[str, str]) -> str:
    """去掉函数表达式中的表别名前缀，便于直接生成表级表达式索引。"""
    cleaned = expr_sql
    for alias in sorted(alias_map.keys(), key=len, reverse=True):
        cleaned = re.sub(rf"\b{re.escape(alias)}\.", "", cleaned, flags=re.IGNORECASE)
    return cleaned


def _parse_jsonb_chain(node, alias_map: Dict[str, str], default_table: str):
    """识别 col->'a'->>'b' / col#>>'{a,b}' 链，返回目标描述或 None。"""
    if not isinstance(node, pg_ast.A_Expr) or not node.name:
        return None
    op = _ast_str(node.name[-1])
    if op not in _JSONB_NAV_OPS:
        return None

    parts: List[str] = []
    cur = node
    while isinstance(cur, pg_ast.A_Expr) and cur.name and _ast_str(cur.name[-1]) in _JSONB_NAV_OPS:
        cur_op = _ast_str(cur.name[-1])
        key_val = _extract_const_value(cur.rexpr)
        if key_val is None:
            return None
        if cur_op in ("#>", "#>>"):
            inner = key_val.strip().strip("{}")
            segs = [s.strip().strip('"') for s in inner.split(",") if s.strip()]
            parts = segs + parts
        else:
            parts.insert(0, key_val)
        cur = cur.lexpr

    col_target = _parse_column_ref(cur, alias_map, default_table)
    if col_target is None or not parts:
        return None
    tname, col = col_target
    field_path = ".".join(parts)
    expr_sql = _strip_alias_from_expr(_node_to_sql(node), alias_map)
    return (tname, col, field_path, "jsonb_path", expr_sql, "")


def _parse_column_ref(node, alias_map: Dict[str, str], default_table: str) -> Optional[Tuple[str, str]]:
    """解析 ColumnRef 为 (table_name, column_name)。"""
    if not isinstance(node, pg_ast.ColumnRef) or not node.fields:
        return None
    fields = [_ast_str(f) for f in node.fields if isinstance(f, pg_ast.String)]
    if not fields:
        return None
    if len(fields) == 1:
        return (default_table, fields[0].lower())
    if len(fields) == 2:
        tname = alias_map.get(fields[0].lower(), fields[0].lower())
        return (tname, fields[1].lower())
    return (fields[-2].lower(), fields[-1].lower())


def _parse_target_expr(node, alias_map: Dict[str, str], default_table: str):
    """解析谓词/排序左侧的目标表达式。

    返回 (table_name, column, field_path, expr_kind, expr_sql, func_name) 或 None。
    """
    if node is None:
        return None
    if isinstance(node, pg_ast.TypeCast):
        return _parse_target_expr(node.arg, alias_map, default_table)

    # 1. 普通列
    col_res = _parse_column_ref(node, alias_map, default_table)
    if col_res is not None:
        tname, col = col_res
        return (tname, col, "", "column", col, "")

    # 2. 复合类型字段访问：(basic_info).chemical_formula / (info).customer.city
    if isinstance(node, pg_ast.A_Indirection):
        base = _parse_column_ref(node.arg, alias_map, default_table)
        if base is not None and node.indirection:
            sub = [_ast_str(s).lower() for s in node.indirection if isinstance(s, pg_ast.String)]
            if sub:
                tname, col = base
                path = ".".join(sub)
                return (tname, col, path, "composite", f"(({col}).{path})", "")

    # 3. JSONB 路径链
    jb = _parse_jsonb_chain(node, alias_map, default_table)
    if jb is not None:
        return jb

    # 4. 函数调用
    if isinstance(node, pg_ast.FuncCall) and node.funcname:
        fname = _ast_str(node.funcname[-1]).lower()
        args = node.args or ()
        # jsonb_extract_path_text(col, 'a', 'b')
        if fname == "jsonb_extract_path_text" and len(args) >= 2:
            base = _parse_column_ref(args[0], alias_map, default_table)
            keys = [_extract_const_value(a) for a in args[1:]]
            if base is not None and all(k is not None for k in keys):
                tname, col = base
                path = ".".join(keys)
                expr_sql = _strip_alias_from_expr(_node_to_sql(node), alias_map)
                return (tname, col, path, "jsonb_path", expr_sql, fname)
        # 通用函数包裹某列（排除聚合和纯常量构造器）
        if not getattr(node, "agg_star", False) and fname not in ("count", "sum", "avg", "min", "max"):
            for arg in args:
                inner = _parse_column_ref(arg, alias_map, default_table)
                if inner is not None:
                    tname, col = inner
                    expr_sql = _strip_alias_from_expr(_node_to_sql(node), alias_map)
                    return (tname, col, "", "func", expr_sql, fname)

    return None


def _classify_predicate_kind(
    operator: str,
    expr_kind: str,
    data_type: str,
    literal_value: Optional[str],
    rhs_hint: str,
    is_join: bool = False,
) -> str:
    """结合列类型、操作符与字面量形态，输出专利定义的谓词形态分类。"""
    if is_join:
        return "join"
    if expr_kind == "func":
        return "func_expr"

    op = operator.upper()
    ft = (data_type or rhs_hint or "").lower()
    is_array = ft.endswith("[]")
    is_jsonb = ft in ("jsonb", "json")
    is_range = ft.endswith("range") or ft in _RANGE_CONSTRUCTORS

    if op == "LIKE":
        if literal_value is not None:
            if literal_value.startswith("%") or literal_value.startswith("_"):
                return "fuzzy_like"
            return "prefix_like"
        return "prefix_like"
    if op == "ILIKE":
        return "fuzzy_like"
    if op == "BETWEEN" or op in (">", ">=", "<", "<="):
        return "range"
    if op == "IN":
        return "in"
    if op == "ANY":
        return "array_any"
    if op == "IS NOT NULL":
        return "is_not_null"
    if op == "@>":
        if is_jsonb:
            return "jsonb_contains"
        if is_array:
            return "array_contains"
        if is_range:
            return "range_contains"
        return "jsonb_contains"
    if op == "<@":
        if is_array:
            return "array_contains"
        if is_range:
            return "range_contains"
        return "jsonb_contains"
    if op == "&&":
        if is_array:
            return "array_overlap"
        if is_range:
            return "range_overlap"
        return "array_overlap"
    if op in ("@?", "@@"):
        return "jsonb_path"
    if op in ("?", "?|", "?&"):
        return "jsonb_exists"
    return "eq"


def _resolve_table_for_column(
    table_name: str,
    column: str,
    tables: List[str],
    catalog: Optional[Dict[str, TableStats]],
) -> str:
    """多表查询未写表前缀时，利用 catalog 归属该列到正确的表。"""
    if table_name and (not catalog or (table_name in catalog and column in catalog[table_name].columns)):
        return table_name
    if catalog:
        for t in tables:
            ts = catalog.get(t)
            if ts and column in ts.columns:
                return t
    return table_name or (tables[0] if tables else "")


def _walk_bool_expr(
    node,
    qid: str,
    alias_map: Dict[str, str],
    tables: List[str],
    default_table: str,
    catalog: Optional[Dict[str, TableStats]],
    location: str,
    out: List[Predicate],
) -> None:
    """递归遍历 WHERE / JOIN ON 布尔表达式树，提取结构化 Predicate。"""
    if node is None:
        return

    if isinstance(node, pg_ast.BoolExpr):
        for arg in node.args or ():
            _walk_bool_expr(arg, qid, alias_map, tables, default_table, catalog, location, out)
        return

    if isinstance(node, pg_ast.NullTest):
        if node.nulltesttype == pg_enums.NullTestType.IS_NOT_NULL:
            tgt = _parse_target_expr(node.arg, alias_map, default_table)
            if tgt is not None:
                tname, col, path, ekind, esql, fname = tgt
                tname = _resolve_table_for_column(tname, col, tables, catalog)
                dtype = resolve_field_type(catalog, tname, col, path)
                out.append(
                    Predicate(
                        qid=qid,
                        table_name=tname,
                        column=col,
                        field_path=path,
                        expr_kind=ekind,
                        expr_sql=esql,
                        operator="IS NOT NULL",
                        predicate_kind="is_not_null",
                        data_type=dtype,
                        func_name=fname,
                        location=location,
                    )
                )
        return

    if not isinstance(node, pg_ast.A_Expr):
        return

    kind = node.kind
    raw_op = _ast_str(node.name[-1]) if node.name else "="

    # AEXPR_OP_ANY：如 'CN-GD' = ANY((info).shipping.region_codes)
    if kind == pg_enums.A_Expr_Kind.AEXPR_OP_ANY:
        tgt = _parse_target_expr(node.rexpr, alias_map, default_table)
        if tgt is not None:
            tname, col, path, ekind, esql, fname = tgt
            tname = _resolve_table_for_column(tname, col, tables, catalog)
            dtype = resolve_field_type(catalog, tname, col, path)
            out.append(
                Predicate(
                    qid=qid,
                    table_name=tname,
                    column=col,
                    field_path=path,
                    expr_kind=ekind,
                    expr_sql=esql,
                    operator="ANY",
                    predicate_kind="array_any",
                    data_type=dtype,
                    literal_value=_extract_const_value(node.lexpr),
                    func_name=fname,
                    location=location,
                )
            )
        return

    left_tgt = _parse_target_expr(node.lexpr, alias_map, default_table)
    right_tgt = _parse_target_expr(node.rexpr, alias_map, default_table)

    # 等值连接：两侧均为列引用（JOIN ON 或跨表 WHERE a.id = b.aid）
    if (
        kind == pg_enums.A_Expr_Kind.AEXPR_OP
        and raw_op == "="
        and left_tgt is not None
        and right_tgt is not None
    ):
        for tgt in (left_tgt, right_tgt):
            tname, col, path, ekind, esql, fname = tgt
            tname = _resolve_table_for_column(tname, col, tables, catalog)
            dtype = resolve_field_type(catalog, tname, col, path)
            out.append(
                Predicate(
                    qid=qid,
                    table_name=tname,
                    column=col,
                    field_path=path,
                    expr_kind=ekind,
                    expr_sql=esql,
                    operator="=",
                    predicate_kind="join",
                    data_type=dtype,
                    func_name=fname,
                    location="JOIN",
                )
            )
        return

    # 确定目标侧与常量侧（支持常量在左侧，如 300 <@ temp_range）
    if left_tgt is not None:
        tgt = left_tgt
        const_node = node.rexpr
        op = raw_op
    elif right_tgt is not None:
        tgt = right_tgt
        const_node = node.lexpr
        op = _FLIP_OP.get(raw_op, raw_op)
    else:
        return

    if kind == pg_enums.A_Expr_Kind.AEXPR_LIKE:
        op = "LIKE"
    elif kind == pg_enums.A_Expr_Kind.AEXPR_ILIKE:
        op = "ILIKE"
    elif kind in (pg_enums.A_Expr_Kind.AEXPR_BETWEEN, pg_enums.A_Expr_Kind.AEXPR_BETWEEN_SYM):
        op = "BETWEEN"
    elif kind == pg_enums.A_Expr_Kind.AEXPR_IN:
        op = "IN"

    tname, col, path, ekind, esql, fname = tgt
    tname = _resolve_table_for_column(tname, col, tables, catalog)
    dtype = resolve_field_type(catalog, tname, col, path)
    rhs_hint = _infer_rhs_type_hint(const_node)
    if not dtype and rhs_hint:
        dtype = rhs_hint
    lit = _extract_const_value(const_node)
    pkind = _classify_predicate_kind(op, ekind, dtype, lit, rhs_hint, is_join=(location == "JOIN"))

    out.append(
        Predicate(
            qid=qid,
            table_name=tname,
            column=col,
            field_path=path,
            expr_kind=ekind,
            expr_sql=esql,
            operator=op,
            predicate_kind=pkind,
            data_type=dtype,
            literal_value=lit,
            func_name=fname,
            location=location,
        )
    )


def _collect_select_aliases(stmt: pg_ast.SelectStmt) -> Set[str]:
    """收集 SELECT 列表中与真实列名不同的输出别名（如 AS created_day），避免 ORDER BY 误识别。"""
    aliases: Set[str] = set()
    for target in stmt.targetList or ():
        if not isinstance(target, pg_ast.ResTarget) or not target.name:
            continue
        aname = target.name.lower()
        if isinstance(target.val, pg_ast.ColumnRef) and target.val.fields:
            last = _ast_str(target.val.fields[-1]).lower()
            if last == aname:
                continue
        aliases.add(aname)
    return aliases


def extract_tables_from_sql(sql: str) -> List[str]:
    """用 pglast 从 SQL 中提取涉及的全部基础表名。"""
    tables: List[str] = []
    try:
        stmts = parse_sql(sql)
    except Exception:
        return tables

    def _visit_select(st):
        if st is None:
            return
        if isinstance(st, pg_ast.ExplainStmt):
            _visit_select(st.query)
            return
        if isinstance(st, pg_ast.SelectStmt):
            if st.withClause:
                for cte in st.withClause.ctes or ():
                    _visit_select(cte.ctequery)
            alias_map: Dict[str, str] = {}
            join_quals: List = []
            _collect_from_tables(st.fromClause, alias_map, tables, join_quals)
            _visit_select(st.larg)
            _visit_select(st.rarg)

    for raw in stmts:
        _visit_select(raw.stmt)
    return tables


def extract_predicates(
    query: WorkloadQuery,
    catalog: Optional[Dict[str, TableStats]] = None,
) -> List[Predicate]:
    """基于 pglast AST 提取查询中的全部结构化谓词、连接条件与排序项。"""
    try:
        stmts = parse_sql(query.sql)
    except Exception:
        return []

    out: List[Predicate] = []

    def _visit_select(st):
        if st is None:
            return
        if isinstance(st, pg_ast.ExplainStmt):
            _visit_select(st.query)
            return
        if not isinstance(st, pg_ast.SelectStmt):
            return

        if st.withClause:
            for cte in st.withClause.ctes or ():
                _visit_select(cte.ctequery)

        alias_map: Dict[str, str] = {}
        tables: List[str] = []
        join_quals: List = []
        _collect_from_tables(st.fromClause, alias_map, tables, join_quals)
        default_table = tables[0] if tables else ""

        # JOIN ON 谓词
        for jq in join_quals:
            _walk_bool_expr(jq, query.qid, alias_map, tables, default_table, catalog, "JOIN", out)

        # WHERE 谓词
        if st.whereClause is not None:
            _walk_bool_expr(
                st.whereClause, query.qid, alias_map, tables, default_table, catalog, "WHERE", out
            )

        # ORDER BY 排序项
        select_aliases = _collect_select_aliases(st)
        for sb in st.sortClause or ():
            if not isinstance(sb, pg_ast.SortBy):
                continue
            tgt = _parse_target_expr(sb.node, alias_map, default_table)
            if tgt is None:
                continue
            tname, col, path, ekind, esql, fname = tgt
            tname = _resolve_table_for_column(tname, col, tables, catalog)
            # 跳过纯 SELECT 别名（如 GROUP BY created_day ORDER BY created_day）
            if ekind == "column" and col in select_aliases:
                if not catalog or tname not in catalog or col not in catalog[tname].columns:
                    continue
            dtype = resolve_field_type(catalog, tname, col, path)
            sort_dir = "DESC" if sb.sortby_dir == pg_enums.SortByDir.SORTBY_DESC else "ASC"
            out.append(
                Predicate(
                    qid=query.qid,
                    table_name=tname,
                    column=col,
                    field_path=path,
                    expr_kind=ekind,
                    expr_sql=esql,
                    operator=sort_dir,
                    predicate_kind="order_by",
                    data_type=dtype,
                    sort_dir=sort_dir,
                    func_name=fname,
                    location="ORDER",
                )
            )

        # UNION / INTERSECT / EXCEPT 分支
        _visit_select(st.larg)
        _visit_select(st.rarg)

    for raw in stmts:
        _visit_select(raw.stmt)

    # 去重（同一查询同一列同形态同操作符只留一次，如 created_at >= ... AND created_at < ... 合并同形态 range）
    dedup: List[Predicate] = []
    seen = set()
    for p in out:
        key = (p.table_name, p.column, p.field_path, p.expr_kind, p.expr_sql, p.predicate_kind, p.operator, p.sort_dir)
        if key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup
