"""基于映射规则库的异构候选索引生成器（对齐专利步骤 2）。

以（列数据类型、操作符、谓词形态、可选数据分布特征）为输入，
依据预构建的 11 条映射规则为每条谓词生成一个或多个结构化 IndexCandidate，
并标注操作符类（opclass）和 what-if 可用性标志（supported_by_what_if）。
"""

import hashlib
import re
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Tuple

from .catalog import normalize_base_type
from .config import CandidateGenConfig
from .models import ColumnStats, IndexCandidate, Predicate, TableStats


_SCALAR_BASE_TYPES = {
    "integer", "numeric", "text", "boolean", "timestamp", "date", "uuid", "bytea",
}

_BRIN_BASE_TYPES = {"timestamp", "date", "integer", "numeric"}

_SPATIAL_TYPES = {
    "geometry", "geography", "point", "box", "circle", "polygon", "path", "line", "lseg",
}


def _safe_ident_part(s: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", s).strip("_").lower()
    return cleaned or "expr"


def _build_index_name(
    table_name: str,
    access_method: str,
    key_exprs: Tuple[str, ...],
    opclass: str,
    sort_dir: str,
    partial_predicate: str,
) -> str:
    parts = ["idx", _safe_ident_part(table_name)]
    for ke in key_exprs:
        parts.append(_safe_ident_part(ke))
    parts.append(access_method.lower())
    if opclass:
        parts.append(_safe_ident_part(opclass))
    if sort_dir == "DESC":
        parts.append("desc")
    if partial_predicate:
        parts.append("part")
    name = "_".join(parts)
    if len(name) > 63:
        digest = hashlib.md5(name.encode("utf-8")).hexdigest()[:6]
        name = f"{name[:56]}_{digest}"
    return name


def _format_key_item(expr: str, opclass: str = "", sort_dir: str = "", is_expr: bool = False) -> str:
    """格式化 CREATE INDEX 括号内的单个键项。"""
    key = expr.strip()
    if is_expr and not (key.startswith("(") and key.endswith(")")):
        key = f"({key})"
    tokens = [key]
    if opclass:
        tokens.append(opclass)
    if sort_dir == "DESC":
        tokens.append("DESC")
    return " ".join(tokens)


def build_candidate_ddl(
    idx_name: str,
    table_name: str,
    key_exprs: Tuple[str, ...],
    access_method: str,
    opclass: str = "",
    sort_dir: str = "",
    partial_predicate: str = "",
    expr_kind: str = "column",
) -> str:
    """生成可直接用于 PostgreSQL 与 hypopg_create_index 的 CREATE INDEX DDL。"""
    am = access_method.lower()
    is_expr = expr_kind in ("composite", "jsonb_path", "func")

    formatted_keys: List[str] = []
    for idx, ke in enumerate(key_exprs):
        # 单列/单表达式把 opclass 与 sort_dir 挂在对应列；多列时 sort_dir 挂在末列
        item_opclass = opclass if len(key_exprs) == 1 else ""
        item_sort = sort_dir if (idx == len(key_exprs) - 1) else ""
        formatted_keys.append(_format_key_item(ke, item_opclass, item_sort, is_expr=is_expr))

    keys_sql = ", ".join(formatted_keys)
    using_sql = "" if am == "btree" else f" USING {am}"
    where_sql = f" WHERE {partial_predicate}" if partial_predicate else ""
    return f"CREATE INDEX {idx_name} ON {table_name}{using_sql} ({keys_sql}){where_sql};"


def _candidate_signature(
    table_name: str,
    key_exprs: Tuple[str, ...],
    access_method: str,
    opclass: str,
    partial_predicate: str,
    sort_dir: str,
) -> Tuple:
    return (
        table_name.lower(),
        tuple(k.lower().strip() for k in key_exprs),
        access_method.lower(),
        opclass.lower(),
        partial_predicate.lower().strip(),
        sort_dir.upper(),
    )


def _is_scalar_type(data_type: str) -> bool:
    ft = (data_type or "").lower().strip()
    if not ft:
        return True
    if ft.endswith("[]") or ft in ("jsonb", "json", "tsvector") or ft.endswith("range"):
        return False
    base = normalize_base_type(ft)
    if base in _SPATIAL_TYPES:
        return False
    return base in _SCALAR_BASE_TYPES


def _is_text_type(data_type: str) -> bool:
    return normalize_base_type(data_type) == "text" or not data_type


def _is_range_or_spatial(data_type: str) -> bool:
    ft = (data_type or "").lower().strip()
    if ft.endswith("range"):
        return True
    return normalize_base_type(ft) in _SPATIAL_TYPES


def _supports_brin(
    pred: Predicate,
    table_stats: Optional[TableStats],
    col_stats: Optional[ColumnStats],
    cfg: type,
) -> bool:
    """判断列是否满足 BRIN 条件：大表 + 物理相关性高 + 时间戳/数值列。"""
    if pred.expr_kind != "column":
        return False
    base = normalize_base_type(pred.data_type)
    if base not in _BRIN_BASE_TYPES:
        return False
    if table_stats is None or col_stats is None:
        return False
    if table_stats.relpages < cfg.BRIN_MIN_RELPAGES:
        return False
    if col_stats.correlation is None:
        return False
    return abs(col_stats.correlation) >= cfg.BRIN_MIN_CORRELATION


class CandidateGenerator:
    """实现专利步骤 2 的 11 条映射规则库与多候选生成器。"""

    def __init__(
        self,
        capability_matrix: Optional[Dict[str, bool]] = None,
        cfg: type = CandidateGenConfig,
    ):
        self.cfg = cfg
        self.capability_matrix = dict(
            capability_matrix if capability_matrix is not None else cfg.WHATIF_CAPABILITY_MATRIX
        )

    def _what_if_supported(self, access_method: str) -> bool:
        return bool(self.capability_matrix.get(access_method.lower(), False))

    def generate(
        self,
        predicates: List[Predicate],
        catalog: Optional[Dict[str, TableStats]] = None,
    ) -> List[IndexCandidate]:
        """根据全部查询的提取谓词和目录统计生成去重后的异构候选集合。"""
        catalog = catalog or {}
        candidates_by_sig: Dict[Tuple, IndexCandidate] = {}

        def _add_candidate(
            table_name: str,
            key_exprs: Tuple[str, ...],
            columns: Tuple[str, ...],
            access_method: str,
            opclass: str,
            partial_predicate: str,
            qid: str,
            reason: str,
            rule_name: str,
            expr_kind: str,
            field_path: str,
            data_type: str,
            sort_dir: str = "",
        ) -> None:
            sig = _candidate_signature(
                table_name, key_exprs, access_method, opclass, partial_predicate, sort_dir
            )
            if sig in candidates_by_sig:
                existing = candidates_by_sig[sig]
                if qid not in existing.affected_qids:
                    existing.affected_qids.append(qid)
                return

            idx_name = _build_index_name(
                table_name, access_method, key_exprs, opclass, sort_dir, partial_predicate
            )
            ddl = build_candidate_ddl(
                idx_name=idx_name,
                table_name=table_name,
                key_exprs=key_exprs,
                access_method=access_method,
                opclass=opclass,
                sort_dir=sort_dir,
                partial_predicate=partial_predicate,
                expr_kind=expr_kind,
            )
            cand = IndexCandidate(
                candidate_id=idx_name,
                table_name=table_name.lower(),
                key_exprs=key_exprs,
                columns=tuple(c.lower() for c in columns),
                access_method=access_method.lower(),
                opclass=opclass,
                partial_predicate=partial_predicate,
                ddl=ddl,
                affected_qids=[qid],
                reason=reason,
                supported_by_what_if=self._what_if_supported(access_method),
                rule_name=rule_name,
                expr_kind=expr_kind,
                field_path=field_path,
                data_type=data_type,
                sort_dir=sort_dir,
            )
            candidates_by_sig[sig] = cand

        # 统计同表同查询的谓词，用于规则 10（重复过滤条件部分索引）和复合 B-Tree 候选
        preds_by_q_table: Dict[Tuple[str, str], List[Predicate]] = defaultdict(list)
        eq_literal_counts: Counter = Counter()

        for p in predicates:
            if not p.table_name or not p.column:
                continue
            preds_by_q_table[(p.qid, p.table_name)].append(p)
            if p.expr_kind == "column" and p.predicate_kind == "eq" and p.literal_value is not None:
                eq_literal_counts[(p.table_name, p.column, p.literal_value)] += 1

        # 逐谓词触发 11 条映射规则（一谓词可生成多个候选）
        for p in predicates:
            if not p.table_name or not p.column:
                continue
            ts = catalog.get(p.table_name.lower())
            cs = ts.columns.get(p.column.lower()) if ts else None
            key_expr = p.expr_sql or p.column
            pk = p.predicate_kind
            dt = p.data_type
            is_sparse = (
                p.expr_kind == "column"
                and cs is not None
                and cs.null_frac >= self.cfg.PARTIAL_MIN_NULL_FRAC
            )

            # ---- Rule 11: 函数谓词 → 表达式索引 ----
            if pk == "func_expr":
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "btree", "", "",
                    p.qid, f"函数谓词 {key_expr} 映射为表达式 B-Tree 索引",
                    "rule11_func_expr", "func", "", dt,
                )
                continue

            # ---- Rule 8: 文本前缀谓词 → B-Tree text_pattern_ops ----
            if pk == "prefix_like" and _is_text_type(dt):
                rule_tag = "rule11_composite_prefix" if p.expr_kind == "composite" else "rule8_text_prefix_pattern"
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "btree", "text_pattern_ops", "",
                    p.qid, f"文本前缀匹配 {key_expr} LIKE 映射为 B-Tree text_pattern_ops",
                    rule_tag, p.expr_kind, p.field_path, dt,
                )
                continue

            # ---- Rule 9: 文本包含/模糊/ILIKE → GIN pg_trgm ----
            if pk == "fuzzy_like" and _is_text_type(dt):
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gin", "gin_trgm_ops", "",
                    p.qid, f"模糊匹配 {key_expr} {p.operator} 映射为 GIN gin_trgm_ops",
                    "rule9_text_fuzzy_trgm", p.expr_kind, p.field_path, dt,
                )
                continue

            # ---- Rule 4: JSONB 包含谓词 → 同时生成 GIN jsonb_path_ops 与 jsonb_ops ----
            if pk == "jsonb_contains":
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gin", "jsonb_path_ops", "",
                    p.qid, f"JSONB 包含查询 {key_expr} @> 映射为紧凑 GIN jsonb_path_ops",
                    "rule4_jsonb_contains_path_ops", p.expr_kind, p.field_path, dt or "jsonb",
                )
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gin", "jsonb_ops", "",
                    p.qid, f"JSONB 包含查询 {key_expr} @> 映射为通用 GIN jsonb_ops",
                    "rule4_jsonb_contains_ops", p.expr_kind, p.field_path, dt or "jsonb",
                )
                continue

            # ---- Rule 5: JSONB 键存在 / JSONPath 谓词 → GIN jsonb_ops（JSONPath 同步备选 jsonb_path_ops） ----
            if pk == "jsonb_exists":
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gin", "jsonb_ops", "",
                    p.qid, f"JSONB 键存在查询 {key_expr} {p.operator} 映射为 GIN jsonb_ops",
                    "rule5_jsonb_exists_ops", p.expr_kind, p.field_path, dt or "jsonb",
                )
                continue

            if pk == "jsonb_path":
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gin", "jsonb_ops", "",
                    p.qid, f"JSONPath 查询 {key_expr} {p.operator} 映射为 GIN jsonb_ops",
                    "rule5_jsonb_path_ops_default", p.expr_kind, p.field_path, dt or "jsonb",
                )
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gin", "jsonb_path_ops", "",
                    p.qid, f"JSONPath 查询 {key_expr} {p.operator} 映射为 GIN jsonb_path_ops 备选",
                    "rule5_jsonb_path_path_ops", p.expr_kind, p.field_path, dt or "jsonb",
                )
                continue

            # ---- Rule 6: 数组包含 / 重叠 / ANY → GIN ----
            if pk in ("array_contains", "array_overlap", "array_any"):
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gin", "", "",
                    p.qid, f"数组操作 {key_expr} {p.operator} 映射为 GIN 索引",
                    "rule6_array_gin", p.expr_kind, p.field_path, dt or "text[]",
                )
                continue

            # ---- Rule 7: 区间重叠 / 包含 / 空间 → GiST（以及区间可选 SP-GiST） ----
            if pk in ("range_overlap", "range_contains") or _is_range_or_spatial(dt):
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "gist", "", "",
                    p.qid, f"区间/空间操作 {key_expr} {p.operator} 映射为 GiST 索引",
                    "rule7_range_spatial_gist", p.expr_kind, p.field_path, dt or "numrange",
                )
                if (dt or "").lower().endswith("range"):
                    _add_candidate(
                        p.table_name, (key_expr,), (p.column,), "spgist", "", "",
                        p.qid, f"区间操作 {key_expr} {p.operator} 映射为 SP-GiST 备选索引",
                        "rule7_range_spgist", p.expr_kind, p.field_path, dt or "numrange",
                    )
                continue

            # ---- Rule 1: 标量等值 / 连接 / IN → B-Tree ----
            if pk in ("eq", "join", "in") and _is_scalar_type(dt):
                rule_tag = "rule11_composite_eq" if p.expr_kind == "composite" else (
                    "rule11_jsonb_path_eq" if p.expr_kind == "jsonb_path" else "rule1_scalar_eq_btree"
                )
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "btree", "", "",
                    p.qid, f"标量等值/连接 {key_expr} {p.operator} 映射为 B-Tree 索引",
                    rule_tag, p.expr_kind, p.field_path, dt,
                )
                if is_sparse:
                    _add_candidate(
                        p.table_name, (key_expr,), (p.column,), "btree", "", f"{p.column} IS NOT NULL",
                        p.qid, f"稀疏列(null_frac={cs.null_frac:.2f}) 等值过滤映射为部分 B-Tree 索引",
                        "rule10_sparse_partial_btree", p.expr_kind, p.field_path, dt,
                    )
                continue

            # ---- Rule 2 & Rule 3 & Rule 10: 标量/时间戳范围或排序 → B-Tree / BRIN / 部分索引 ----
            if pk in ("range", "order_by") and _is_scalar_type(dt):
                sort_dir = "DESC" if (pk == "order_by" and p.sort_dir == "DESC") else ""
                _add_candidate(
                    p.table_name, (key_expr,), (p.column,), "btree", "", "",
                    p.qid, f"标量范围/排序 {key_expr} {p.operator} 映射为 B-Tree 索引",
                    "rule2_scalar_range_order_btree", p.expr_kind, p.field_path, dt,
                    sort_dir=sort_dir,
                )
                # 稀疏列附加部分索引候选（如 tmit_k WHERE tmit_k IS NOT NULL）
                if is_sparse:
                    _add_candidate(
                        p.table_name, (key_expr,), (p.column,), "btree", "", f"{p.column} IS NOT NULL",
                        p.qid, f"稀疏列(null_frac={cs.null_frac:.2f}) 范围/排序映射为部分 B-Tree 索引",
                        "rule10_sparse_partial_btree", p.expr_kind, p.field_path, dt,
                        sort_dir=sort_dir,
                    )
                # 大表且高物理相关列范围查询：同时生成 BRIN 候选
                if pk == "range" and _supports_brin(p, ts, cs, self.cfg):
                    _add_candidate(
                        p.table_name, (key_expr,), (p.column,), "brin", "", "",
                        p.qid,
                        f"大表(pages={ts.relpages}) 高物理相关(corr={cs.correlation:.2f}) 范围过滤映射为 BRIN 索引",
                        "rule3_correlated_range_brin", "column", "", dt,
                    )
                continue

        # ---- Rule 10 (高选择性重复等值过滤条件) & 多列复合 B-Tree 候选 ----
        if self.cfg.ENABLE_MULTI_COLUMN_BTREE:
            for (qid, tname), qpreds in preds_by_q_table.items():
                eq_cols: List[Predicate] = []
                range_cols: List[Predicate] = []
                seen_col = set()
                for p in qpreds:
                    if p.expr_kind != "column" or not _is_scalar_type(p.data_type):
                        continue
                    if p.column in seen_col:
                        continue
                    if p.predicate_kind == "eq":
                        eq_cols.append(p)
                        seen_col.add(p.column)
                    elif p.predicate_kind in ("range", "order_by"):
                        range_cols.append(p)
                        seen_col.add(p.column)

                # 等值列 + 范围/排序列 → 经典双列复合 B-Tree (eq_col, range_col)
                for ep in eq_cols:
                    for rp in range_cols:
                        if ep.column == rp.column:
                            continue
                        _add_candidate(
                            tname,
                            (ep.column, rp.column),
                            (ep.column, rp.column),
                            "btree",
                            "",
                            "",
                            qid,
                            f"同查询标量组合 ({ep.column} 等值 + {rp.column} 范围) 映射为复合 B-Tree 索引",
                            "rule1_2_composite_btree",
                            "multi_column",
                            "",
                            f"{ep.data_type},{rp.data_type}",
                        )
                        # 若该等值条件在 workload 中重复出现 >= 2 次，额外生成高选择性部分索引
                        if (
                            ep.literal_value is not None
                            and eq_literal_counts[(tname, ep.column, ep.literal_value)] >= 2
                        ):
                            escaped = ep.literal_value.replace("'", "''")
                            part_pred = f"{ep.column} = '{escaped}'"
                            _add_candidate(
                                tname,
                                (rp.column,),
                                (rp.column,),
                                "btree",
                                "",
                                part_pred,
                                qid,
                                f"重复等值条件 ({part_pred}) 映射为部分 B-Tree 索引",
                                "rule10_repeated_filter_partial",
                                "column",
                                "",
                                rp.data_type,
                            )

        return list(candidates_by_sig.values())
