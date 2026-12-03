"""基于 pglast AST 的复杂数据类型结构化谓词提取器。

支持标量、复合类型 (col).field、JSONB 路径链、数组、范围类型、
文本前缀/模糊匹配、函数表达式、JOIN 与 ORDER BY 提取。
"""

import re
from typing import Dict, List, Optional, Set, Tuple

from pglast import ast as pg_ast
from pglast import enums as pg_enums
from pglast.stream import RawStream

from .catalog import resolve_field_type
from .models import Predicate, TableStats, WorkloadQuery
from .parser import parse_sql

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
