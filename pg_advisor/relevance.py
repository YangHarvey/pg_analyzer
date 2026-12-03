"""类型语义适用性剪枝与稀疏候选-查询相关性矩阵（对齐专利步骤 3）。

基于四要素：
  1. 数据类型（data_type）
  2. 操作符（operator）
  3. 操作符类（opclass）
  4. 谓词形态（predicate_kind）
判定每个候选索引 i 对查询 q 的适用性 A(i, q) ∈ {0, 1}，
在调用优化器或代理估计器之前剔除语义上不可能受益的 (i, q) 对。
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Set, Tuple

from .catalog import normalize_base_type
from .models import IndexCandidate, Predicate, WorkloadQuery


def _expr_matches(cand: IndexCandidate, pred: Predicate) -> bool:
    """检查候选索引的主导键与谓词的目标列/表达式是否对齐。"""
    if cand.table_name != pred.table_name:
        return False

    # 复合多列 B-Tree：最左前缀或组合列匹配由查询级别检查，单谓词先看是否命中任意前缀列
    if cand.expr_kind == "multi_column":
        return pred.expr_kind == "column" and pred.column in cand.columns

    if cand.expr_kind != pred.expr_kind:
        return False
    if cand.columns[0] != pred.column:
        return False

    if cand.expr_kind in ("composite", "jsonb_path"):
        return cand.field_path.lower() == pred.field_path.lower()
    if cand.expr_kind == "func":
        return cand.key_exprs[0].lower().strip() == pred.expr_sql.lower().strip()
    return True


def _partial_predicate_implied(cand: IndexCandidate, q_preds: List[Predicate]) -> bool:
    """检查查询谓词是否蕴含部分索引的 WHERE 条件。"""
    pp = (cand.partial_predicate or "").strip()
    if not pp:
        return True

    pp_lower = pp.lower()
    # 形式 1: "<col> is not null"
    if pp_lower.endswith(" is not null"):
        col = pp_lower[: -len(" is not null")].strip()
        for p in q_preds:
            if p.table_name == cand.table_name and p.column == col and p.expr_kind == "column":
                # 严格过滤谓词（不含纯 ORDER BY）在 PostgreSQL 中天然蕴含 col IS NOT NULL
                if p.predicate_kind in ("eq", "range", "in", "join", "prefix_like", "fuzzy_like", "is_not_null"):
                    return True
        return False

    # 形式 2: "<col> = '<val>'"
    if "=" in pp:
        left, right = pp.split("=", 1)
        col = left.strip().lower()
        val = right.strip().strip("'").replace("''", "'")
        for p in q_preds:
            if (
                p.table_name == cand.table_name
                and p.column == col
                and p.predicate_kind == "eq"
                and p.literal_value == val
            ):
                return True
        return False

    return True


def is_predicate_supported(cand: IndexCandidate, pred: Predicate) -> bool:
    """基于四要素（数据类型 × 操作符 × 操作符类 × 谓词形态）判断单谓词语义适用性。"""
    if not _expr_matches(cand, pred):
        return False

    am = cand.access_method.lower()
    opc = cand.opclass.lower()
    pk = pred.predicate_kind
    dt = (pred.data_type or cand.data_type or "").lower()
    base_dt = normalize_base_type(dt)

    if am == "btree":
        if opc == "text_pattern_ops":
            return base_dt == "text" and pk in ("prefix_like", "eq")
        # 默认 B-Tree ops：不支持非 C locale 下的 LIKE/ILIKE、不支持容器/区间/空间操作
        if dt.endswith("[]") or dt in ("jsonb", "json") or dt.endswith("range"):
            return False
        if pk == "func_expr":
            return cand.expr_kind == "func"
        return pk in ("eq", "range", "in", "join", "order_by")

    if am == "hash":
        return pk in ("eq", "join")

    if am == "brin":
        # BRIN 仅支持范围与等值块剪枝，不支持 ORDER BY 消排序或 LIKE
        return pk in ("range", "eq")

    if am == "gin":
        if opc == "jsonb_path_ops":
            return dt in ("jsonb", "json") and pk in ("jsonb_contains", "jsonb_path")
        if opc == "jsonb_ops":
            return dt in ("jsonb", "json") and pk in ("jsonb_contains", "jsonb_exists", "jsonb_path")
        if opc == "gin_trgm_ops":
            return base_dt == "text" and pk in ("fuzzy_like", "prefix_like")
        # 默认 array_ops
        return dt.endswith("[]") and pk in ("array_contains", "array_overlap", "array_any")

    if am in ("gist", "spgist"):
        if dt.endswith("range") or base_dt in ("geometry", "geography", "point", "box", "polygon", "circle"):
            return pk in ("range_overlap", "range_contains")
        return False

    return False


def is_candidate_applicable(cand: IndexCandidate, q_preds: List[Predicate]) -> bool:
    """计算 A(i, q) ∈ {0, 1}：候选索引 i 能否支持查询 q 中的至少一个谓词。"""
    if not q_preds:
        return False

    # 部分索引先验检查：查询必须蕴含部分索引 WHERE 谓词
    if not _partial_predicate_implied(cand, q_preds):
        return False

    # 多列复合 B-Tree：最左前缀列必须被查询中的标量谓词命中
    if cand.expr_kind == "multi_column":
        lead_col = cand.columns[0]
        return any(
            p.table_name == cand.table_name
            and p.expr_kind == "column"
            and p.column == lead_col
            and is_predicate_supported(cand, p)
            for p in q_preds
        )

    return any(is_predicate_supported(cand, p) for p in q_preds)


@dataclass
class RelevanceMatrix:
    """稀疏候选-查询相关性矩阵，仅存储 A(i, q) = 1 的边。"""
    candidate_ids: List[str]
    query_ids: List[str]
    cand_to_queries: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    query_to_cands: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    nonzero_pairs: Set[Tuple[str, str]] = field(default_factory=set)

    @property
    def total_pairs(self) -> int:
        return len(self.candidate_ids) * len(self.query_ids)

    @property
    def kept_pairs(self) -> int:
        return len(self.nonzero_pairs)

    @property
    def pruned_pairs(self) -> int:
        return self.total_pairs - self.kept_pairs

    @property
    def pruning_ratio(self) -> float:
        return (self.pruned_pairs / self.total_pairs) if self.total_pairs > 0 else 0.0

    def get(self, candidate_id: str, qid: str) -> int:
        return 1 if (candidate_id, qid) in self.nonzero_pairs else 0

    def queries_for(self, candidate_id: str) -> List[str]:
        return self.cand_to_queries.get(candidate_id, [])

    def candidates_for(self, qid: str) -> List[str]:
        return self.query_to_cands.get(qid, [])


def build_relevance_matrix(
    candidates: List[IndexCandidate],
    queries: List[WorkloadQuery],
    predicates_by_qid: Dict[str, List[Predicate]],
) -> RelevanceMatrix:
    """构建稀疏候选-查询相关性矩阵并剔除 A(i, q) = 0 的无效对。"""
    matrix = RelevanceMatrix(
        candidate_ids=[c.candidate_id for c in candidates],
        query_ids=[q.qid for q in queries],
    )
    for cand in candidates:
        for q in queries:
            q_preds = predicates_by_qid.get(q.qid, [])
            if is_candidate_applicable(cand, q_preds):
                matrix.nonzero_pairs.add((cand.candidate_id, q.qid))
                matrix.cand_to_queries[cand.candidate_id].append(q.qid)
                matrix.query_to_cands[q.qid].append(cand.candidate_id)
    return matrix
