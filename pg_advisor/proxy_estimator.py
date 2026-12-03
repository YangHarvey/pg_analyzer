"""类型特定代理收益估计器（对齐专利步骤 4.2 与实施例二）。

针对 HypoPG 不支持的异构索引（GIN / GiST / SP-GiST），以及实施例二全代理场景下的
B-Tree / BRIN / Hash，以当前基线代价 Cost(q | S)（PG cost units）为统一基准，
结合采样选择率 sel(q) 与访问方法特定统计特征计算替代读收益：
  B_proxy(i, q | S) = max(0, Cost(q | S) - C_proxy(i, q))
"""

import math
from typing import Dict, List, Optional

from .config import CalibrationConfig
from .models import BenefitEstimate, ColumnStats, IndexCandidate, Predicate, TableStats, WorkloadQuery
from .sampler import SampleSandbox
from .whatif import ProxyEstimator


def estimate_hit_heap_pages(relpages: int, reltuples: int, selectivity: float) -> float:
    """用 Mackert-Lohman / Yao 连续近似估算命中 selectivity * reltuples 行所触及的堆页数。"""
    pages = max(float(relpages), 1.0)
    rows = max(float(reltuples), 1.0)
    matched_rows = max(0.0, min(rows, selectivity * rows))
    if matched_rows <= 0.0:
        return 0.0
    # P * (1 - exp(-k / P)) 在大表上数值稳定且与经典 Yao 公式高度一致
    ratio = matched_rows / pages
    if ratio > 40.0:
        return pages
    return pages * (1.0 - math.exp(-ratio))


def estimate_proxy_index_bytes(
    cand: IndexCandidate,
    ts: Optional[TableStats],
    cs: Optional[ColumnStats],
    avg_keys_per_row: float = 1.0,
) -> int:
    """无 HypoPG 时的索引存储大小先验估计（字节），供 Phase 2 采样校准前参考。"""
    rows = max(ts.reltuples if ts else 100_000, 1)
    width = max(cs.avg_width if (cs and cs.avg_width > 0) else 16, 8)
    am = cand.access_method.lower()
    opc = cand.opclass.lower()

    if am == "brin":
        pages = max(ts.relpages if ts else 1000, 1)
        return int(max(24_576, (pages / 128.0) * (width + 24)))
    if am == "gin":
        if opc == "jsonb_path_ops":
            # 仅存 32-bit 路径哈希 + TID posting list，比 jsonb_ops 紧凑约 2~3 倍
            return int(rows * max(1.0, avg_keys_per_row) * 8.0)
        if opc == "jsonb_ops":
            return int(rows * max(1.0, avg_keys_per_row) * 18.0)
        if opc == "gin_trgm_ops":
            return int(rows * max(1.0, avg_keys_per_row) * 10.0)
        # array_ops
        return int(rows * max(0.5, avg_keys_per_row) * 12.0)
    if am == "gist":
        return int(rows * (width + 40) * 1.45)
    if am == "spgist":
        return int(rows * (width + 32) * 1.15)
    # btree / hash
    scale = (1.0 - cs.null_frac) if (cand.partial_predicate and cs) else 1.0
    return int(rows * max(scale, 0.05) * (width + 24) * 1.15)


class TypeAwareProxyEstimator(ProxyEstimator):
    """基于采样选择率与访问方法特定统计特征的代理收益估计器。"""

    def __init__(
        self,
        sandbox: SampleSandbox,
        catalog: Dict[str, TableStats],
        predicates_by_qid: Optional[Dict[str, List[Predicate]]] = None,
        cfg: type = CalibrationConfig,
    ):
        self.sandbox = sandbox
        self.catalog = catalog
        self.predicates_by_qid = predicates_by_qid or {}
        self.cfg = cfg

    def _query_has_jsonpath(self, qid: str, col: str) -> bool:
        for p in self.predicates_by_qid.get(qid, []):
            if p.column == col and p.predicate_kind == "jsonb_path":
                return True
        return False

    def _query_has_contains_vs_overlap(self, qid: str, col: str) -> str:
        for p in self.predicates_by_qid.get(qid, []):
            if p.column == col:
                return p.predicate_kind
        return ""

    def estimate_candidate(
        self,
        candidate: IndexCandidate,
        queries: List[WorkloadQuery],
        baseline_costs: Dict[str, float],
        selected: List[IndexCandidate],
    ) -> List[BenefitEstimate]:
        tname = candidate.table_name.lower()
        ts = self.catalog.get(tname)
        lead_col = candidate.columns[0] if candidate.columns else ""
        cs = ts.columns.get(lead_col) if ts else None

        relpages = max(ts.relpages if ts else 10_000, 1)
        reltuples = max(ts.reltuples if ts else 100_000, 1)
        am = candidate.access_method.lower()
        opc = candidate.opclass.lower()

        # 采集访问方法特定统计特征（按列缓存）
        gin_stats = {"avg_keys_per_row": 1.0, "element_cardinality": 100.0}
        gist_stats = {"overlap_rate": 0.15, "bbox_quality": 0.85}
        if am == "gin":
            gin_stats = self.sandbox.measure_gin_stats(tname, lead_col, candidate.data_type)
        elif am in ("gist", "spgist"):
            gist_stats = self.sandbox.measure_gist_stats(tname, lead_col, candidate.data_type)

        est_bytes = estimate_proxy_index_bytes(
            candidate, ts, cs, avg_keys_per_row=gin_stats["avg_keys_per_row"]
        )

        out: List[BenefitEstimate] = []
        for q in queries:
            base_cost = baseline_costs.get(q.qid, 0.0)
            sel = self.sandbox.measure_selectivity(tname, q)
            hit_pages = estimate_hit_heap_pages(relpages, reltuples, sel)
            matched_rows = sel * reltuples
            # PostgreSQL Bitmap Heap Scan 按物理页号排序顺序读取，命中页增多时
            # I/O 代价迅速从 random_page_cost 趋近于 seq_page_cost
            rand_weight = 1.0 / (1.0 + math.sqrt(hit_pages / 256.0))
            eff_page_cost = (
                self.cfg.SEQ_PAGE_COST
                + (self.cfg.RANDOM_PAGE_COST - self.cfg.SEQ_PAGE_COST) * rand_weight
            )
            heap_cost = hit_pages * eff_page_cost + matched_rows * self.cfg.CPU_TUPLE_COST

            features: Dict[str, float] = {"selectivity": sel}

            if am == "gin":
                avg_keys = gin_stats["avg_keys_per_row"]
                elem_card = gin_stats["element_cardinality"]
                is_jsonpath = self._query_has_jsonpath(q.qid, lead_col)
                if opc == "jsonb_path_ops":
                    op_factor = 0.65
                    # jsonb_path_ops 对带数值过滤的 @? 只能做存在性初筛，需要更高 recheck
                    recheck = 0.35 if is_jsonpath else 0.05
                elif opc == "jsonb_ops":
                    op_factor = 1.0
                    recheck = 0.25 if is_jsonpath else 0.08
                elif opc == "gin_trgm_ops":
                    op_factor = 1.25
                    recheck = 0.30
                else:
                    # array_ops
                    op_factor = 0.85
                    recheck = 0.05

                posting_pages = max(1.0, (matched_rows * 6.0) / 8192.0) * op_factor
                gin_lookup = (
                    math.log2(max(elem_card, 2.0)) * self.cfg.RANDOM_PAGE_COST
                    + posting_pages * self.cfg.SEQ_PAGE_COST
                    + matched_rows * self.cfg.CPU_INDEX_TUPLE_COST * op_factor
                )
                recheck_cost = matched_rows * recheck * (self.cfg.CPU_TUPLE_COST * 4.0)
                idx_cost = gin_lookup + heap_cost + recheck_cost

                features.update(
                    {
                        "avg_keys_per_row": avg_keys,
                        "element_cardinality": elem_card,
                        "posting_scale": matched_rows,
                        "is_path_ops": 1.0 if opc == "jsonb_path_ops" else 0.0,
                        "recheck_ratio": recheck,
                    }
                )

            elif am in ("gist", "spgist"):
                overlap = gist_stats["overlap_rate"]
                bbox_q = gist_stats["bbox_quality"]
                pkind = self._query_has_contains_vs_overlap(q.qid, lead_col)
                # 区间重叠 && 通常比点包含 @> 触发更多子树分支
                op_mul = 1.25 if pkind == "range_overlap" else 1.0
                if am == "spgist":
                    tree_factor = (0.85 + 2.0 * overlap) * op_mul
                    recheck = min(0.45, 0.08 + 0.25 * overlap)
                else:
                    tree_factor = (1.0 + 3.0 * overlap) * op_mul
                    recheck = min(0.55, 0.12 + 0.35 * overlap)

                idx_pages = max(1.0, (est_bytes / 8192.0) * min(1.0, sel * tree_factor + 0.002))
                tree_cost = (
                    math.log2(max(reltuples, 2.0)) * self.cfg.RANDOM_PAGE_COST * tree_factor
                    + idx_pages * (self.cfg.RANDOM_PAGE_COST * 0.5)
                    + matched_rows * self.cfg.CPU_INDEX_TUPLE_COST
                )
                recheck_cost = matched_rows * recheck * (self.cfg.CPU_TUPLE_COST * 3.0)
                idx_cost = tree_cost + heap_cost + recheck_cost

                features.update(
                    {
                        "overlap_rate": overlap,
                        "bbox_quality": bbox_q,
                        "recheck_ratio": recheck,
                    }
                )

            elif am == "brin":
                corr = abs(cs.correlation) if (cs and cs.correlation is not None) else 0.0
                # 块范围扫描比例受物理相关性强烈主导
                scan_frac = min(1.0, sel + (1.0 - corr) * 0.85 + 0.005)
                prune_rate = max(0.0, 1.0 - scan_frac)
                idx_cost = (
                    max(1.0, relpages / 128.0) * 0.05
                    + (relpages * scan_frac) * self.cfg.SEQ_PAGE_COST
                    + (reltuples * scan_frac) * self.cfg.CPU_TUPLE_COST
                )
                features.update(
                    {
                        "correlation": corr,
                        "pages_per_range": 128.0,
                        "relpages": float(relpages),
                        "block_prune_rate": prune_rate,
                    }
                )

            else:
                # B-Tree / Hash 全代理模式（实施例二）
                corr = abs(cs.correlation) if (cs and cs.correlation is not None) else 0.0
                btree_page_cost = (
                    self.cfg.SEQ_PAGE_COST * corr
                    + self.cfg.RANDOM_PAGE_COST * (1.0 - corr)
                )
                tree_cost = (
                    math.log2(max(reltuples, 2.0)) * self.cfg.RANDOM_PAGE_COST
                    + matched_rows * self.cfg.CPU_INDEX_TUPLE_COST
                )
                idx_cost = tree_cost + hit_pages * btree_page_cost + matched_rows * self.cfg.CPU_TUPLE_COST
                features.update(
                    {
                        "correlation": corr,
                        "ndistinct": float(cs.n_distinct) if cs else 0.0,
                    }
                )

            raw_benefit = max(0.0, base_cost - idx_cost)
            out.append(
                BenefitEstimate(
                    candidate_id=candidate.candidate_id,
                    qid=q.qid,
                    channel="proxy",
                    baseline_cost=base_cost,
                    with_index_cost=idx_cost,
                    raw_benefit=raw_benefit,
                    index_used=(raw_benefit > 0.0),
                    est_index_bytes=est_bytes,
                    note=f"proxy_{am}(sel={sel:.4f})",
                    selectivity=sel,
                    features=features,
                )
            )

        return out
