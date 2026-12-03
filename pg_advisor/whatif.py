"""What-if 分流收益估计器（对齐专利步骤 4）。

根据候选索引的 supported_by_what_if 标志将候选分流到两条估计通道：
  1. What-if 通道（B-Tree / Hash / BRIN / Bloom）：
     基于 PostgreSQL HypoPG 扩展创建假设索引，仅针对相关性矩阵中 A(i, q) = 1 的查询
     调用 EXPLAIN (FORMAT JSON)，计算边际代价差：
       B_whatif(i, q | S) = max(0, Cost(q | S) - Cost(q | S U {i}))
  2. Proxy 通道（GIN / GiST / SP-GiST 等不支持 what-if 的访问方法）：
     通过 ProxyEstimator 抽象接口接入。Phase 1 提供 PendingProxyEstimator 记录基线代价与
     受影响查询，Phase 2 在此无缝接入类型特定代理估计器与多保真度采样校准。
"""

import json
import re
from abc import ABC, abstractmethod
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .models import BenefitEstimate, IndexCandidate, TableStats, WorkloadQuery
from .relevance import RelevanceMatrix


_PARAM_INDEX_RE = re.compile(r"\$(\d+)")


def _plan_uses_index(plan_node: dict, target_index_name: str) -> bool:
    """递归检查 EXPLAIN JSON 计划树中是否命中指定的假设索引名。"""
    if not isinstance(plan_node, dict):
        return False
    if plan_node.get("Index Name") == target_index_name:
        return True
    for child in plan_node.get("Plans", []) or []:
        if _plan_uses_index(child, target_index_name):
            return True
    return False


def _explain_query_cost(
    conn,
    query: WorkloadQuery,
    target_index_name: Optional[str] = None,
) -> Tuple[Optional[float], bool, str]:
    """对单条查询执行 EXPLAIN (FORMAT JSON)，返回 (total_cost, index_used, error_msg)。"""
    with conn.cursor() as cur:
        try:
            if not query.is_parameterized:
                cur.execute("EXPLAIN (FORMAT JSON) " + query.sql)
                raw = cur.fetchone()[0]
            else:
                # 兼容 pg_stat_statements 归一化含 $1/$2 的查询
                nums = [int(m.group(1)) for m in _PARAM_INDEX_RE.finditer(query.sql)]
                max_p = max(nums) if nums else 0
                cur.execute("SET LOCAL plan_cache_mode = 'force_generic_plan'")
                cur.execute("DEALLOCATE ALL")
                cur.execute(f"PREPARE _pga_wi AS {query.sql}")
                null_args = ", ".join(["NULL"] * max_p)
                exec_sql = f"EXECUTE _pga_wi({null_args})" if max_p > 0 else "EXECUTE _pga_wi"
                cur.execute("EXPLAIN (FORMAT JSON) " + exec_sql)
                raw = cur.fetchone()[0]
                cur.execute("DEALLOCATE _pga_wi")
        except Exception as exc:
            conn.rollback()
            return None, False, str(exc).splitlines()[0]

    data = json.loads(raw) if isinstance(raw, str) else raw
    plan = data[0]["Plan"]
    total_cost = float(plan.get("Total Cost", 0.0))
    used = _plan_uses_index(plan, target_index_name) if target_index_name else False
    return total_cost, used, ""


class ProxyEstimator(ABC):
    """非 What-if 候选索引（GIN / GiST / SP-GiST）的代理收益估计器抽象接口。"""

    @abstractmethod
    def estimate_candidate(
        self,
        candidate: IndexCandidate,
        queries: List[WorkloadQuery],
        baseline_costs: Dict[str, float],
        selected: List[IndexCandidate],
    ) -> List[BenefitEstimate]:
        """估算单个不支持 what-if 的候选索引对适用查询列表的收益。"""


class PendingProxyEstimator(ProxyEstimator):
    """Phase 1 占位代理估计器：保留基线代价与分流标记，供 Phase 2 替换为采样代理估计器。"""

    def estimate_candidate(
        self,
        candidate: IndexCandidate,
        queries: List[WorkloadQuery],
        baseline_costs: Dict[str, float],
        selected: List[IndexCandidate],
    ) -> List[BenefitEstimate]:
        out: List[BenefitEstimate] = []
        for q in queries:
            base = baseline_costs.get(q.qid, 0.0)
            out.append(
                BenefitEstimate(
                    candidate_id=candidate.candidate_id,
                    qid=q.qid,
                    channel="proxy_pending",
                    baseline_cost=base,
                    with_index_cost=None,
                    raw_benefit=0.0,
                    index_used=False,
                    est_index_bytes=0,
                    note=f"{candidate.access_method.upper()} 不支持 HypoPG，已分流至 Proxy 通道（待 Phase 2 估计）",
                )
            )
        return out


class HypoPGWhatIfEstimator:
    """基于 HypoPG 的 What-if 边际收益估计器。"""

    def __init__(
        self,
        conn,
        catalog: Optional[Dict[str, TableStats]] = None,
        ignore_existing: bool = False,
    ):
        self.conn = conn
        self.catalog = catalog or {}
        self.ignore_existing = ignore_existing
        self._hidden_oids: List[int] = []
        self._baseline_cache: Dict[Tuple[frozenset, str], float] = {}

    def _ensure_extension(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'hypopg'")
            if cur.fetchone() is None:
                raise RuntimeError(
                    "当前数据库未安装 hypopg 扩展，请先执行 CREATE EXTENSION hypopg;"
                )

    def _hide_existing_indexes(self) -> None:
        if not self.ignore_existing:
            return
        oids: List[int] = []
        for ts in self.catalog.values():
            for idx in ts.existing_indexes:
                oids.append(idx.oid)
        if not oids:
            return
        with self.conn.cursor() as cur:
            for oid in oids:
                cur.execute("SELECT hypopg_hide_index(%s)", (oid,))
        self.conn.commit()
        self._hidden_oids = oids

    def _reset_session(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT hypopg_reset()")
            if self._hidden_oids:
                cur.execute("SELECT hypopg_unhide_all_indexes()")
        self.conn.commit()
        self._hidden_oids = []

    def _create_hypo_index(self, ddl: str) -> Tuple[Optional[int], str, int, str]:
        """创建单个假设索引，返回 (oid, hypopg_index_name, est_bytes, error_msg)。"""
        with self.conn.cursor() as cur:
            try:
                cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s)", (ddl,))
                row = cur.fetchone()
                if not row:
                    return None, "", 0, "hypopg_create_index 未返回结果"
                oid, idx_name = int(row[0]), str(row[1])
                cur.execute("SELECT hypopg_relation_size(%s)", (oid,))
                size_row = cur.fetchone()
                est_bytes = int(size_row[0] or 0) if size_row else 0
                return oid, idx_name, est_bytes, ""
            except Exception as exc:
                self.conn.rollback()
                return None, "", 0, str(exc).splitlines()[0]

    def _drop_hypo_index(self, oid: int) -> None:
        with self.conn.cursor() as cur:
            try:
                cur.execute("SELECT hypopg_drop_index(%s)", (oid,))
            except Exception:
                self.conn.rollback()

    def _setup_selected_set(self, selected: List[IndexCandidate]) -> List[int]:
        """将已选索引集合 S 中支持 what-if 的索引创建为假设索引。"""
        created_oids: List[int] = []
        for c in selected:
            if not c.supported_by_what_if:
                continue
            oid, _, _, _ = self._create_hypo_index(c.ddl)
            if oid is not None:
                created_oids.append(oid)
        return created_oids

    def compute_baseline_costs(
        self,
        queries: Iterable[WorkloadQuery],
        selected: Optional[List[IndexCandidate]] = None,
    ) -> Dict[str, float]:
        """在已选集合 S 下计算并缓存查询基线代价 Cost(q | S)。"""
        selected = selected or []
        sel_key = frozenset(c.candidate_id for c in selected if c.supported_by_what_if)
        out: Dict[str, float] = {}
        missing: List[WorkloadQuery] = []
        for q in queries:
            ck = (sel_key, q.qid)
            if ck in self._baseline_cache:
                out[q.qid] = self._baseline_cache[ck]
            else:
                missing.append(q)

        if not missing:
            return out

        for q in missing:
            cost, _, _ = _explain_query_cost(self.conn, q)
            val = cost if cost is not None else 0.0
            self._baseline_cache[(sel_key, q.qid)] = val
            out[q.qid] = val
        return out

    def estimate_all(
        self,
        candidates: List[IndexCandidate],
        queries: List[WorkloadQuery],
        matrix: RelevanceMatrix,
        selected: Optional[List[IndexCandidate]] = None,
        proxy_estimator: Optional[ProxyEstimator] = None,
    ) -> Tuple[Dict[str, List[BenefitEstimate]], Dict[str, float]]:
        """按 supported_by_what_if 分流估算所有候选相对于已选集合 S 的初始收益。

        返回:
          - estimates_by_cid: {candidate_id: [BenefitEstimate, ...]}
          - baseline_costs:   {qid: Cost(q | S)}
        """
        selected = selected or []
        selected_ids: Set[str] = {c.candidate_id for c in selected}
        proxy = proxy_estimator or PendingProxyEstimator()
        q_by_id = {q.qid: q for q in queries}

        self._ensure_extension()
        estimates_by_cid: Dict[str, List[BenefitEstimate]] = {}

        try:
            with self.conn.cursor() as cur:
                cur.execute("SELECT hypopg_reset()")
                cur.execute("SELECT hypopg_unhide_all_indexes()")
            self.conn.commit()

            self._hide_existing_indexes()
            self._setup_selected_set(selected)

            # 1. 基线代价 Cost(q | S)
            baseline_costs = self.compute_baseline_costs(queries, selected)

            # 2. 按 what-if 可用性分流
            for cand in candidates:
                if cand.candidate_id in selected_ids:
                    continue
                target_qids = matrix.queries_for(cand.candidate_id)
                target_queries = [q_by_id[qid] for qid in target_qids if qid in q_by_id]
                if not target_queries:
                    estimates_by_cid[cand.candidate_id] = []
                    continue

                if not cand.supported_by_what_if:
                    estimates_by_cid[cand.candidate_id] = proxy.estimate_candidate(
                        cand, target_queries, baseline_costs, selected
                    )
                    continue

                # What-if 通道：创建假设索引 i → 仅评估 A(i, q)=1 的查询 → 拆除假设索引 i
                oid, hypo_name, est_bytes, err = self._create_hypo_index(cand.ddl)
                if oid is None:
                    estimates_by_cid[cand.candidate_id] = [
                        BenefitEstimate(
                            candidate_id=cand.candidate_id,
                            qid=q.qid,
                            channel="what_if",
                            baseline_cost=baseline_costs.get(q.qid, 0.0),
                            with_index_cost=None,
                            raw_benefit=0.0,
                            index_used=False,
                            est_index_bytes=0,
                            note=f"hypopg 创建失败: {err}",
                        )
                        for q in target_queries
                    ]
                    continue

                cand_ests: List[BenefitEstimate] = []
                try:
                    for q in target_queries:
                        base_cost = baseline_costs.get(q.qid, 0.0)
                        with_cost, used, q_err = _explain_query_cost(self.conn, q, hypo_name)
                        if with_cost is None:
                            cand_ests.append(
                                BenefitEstimate(
                                    candidate_id=cand.candidate_id,
                                    qid=q.qid,
                                    channel="what_if",
                                    baseline_cost=base_cost,
                                    with_index_cost=None,
                                    raw_benefit=0.0,
                                    index_used=False,
                                    est_index_bytes=est_bytes,
                                    note=f"EXPLAIN 失败: {q_err}",
                                )
                            )
                        else:
                            benefit = max(0.0, base_cost - with_cost)
                            cand_ests.append(
                                BenefitEstimate(
                                    candidate_id=cand.candidate_id,
                                    qid=q.qid,
                                    channel="what_if",
                                    baseline_cost=base_cost,
                                    with_index_cost=with_cost,
                                    raw_benefit=benefit,
                                    index_used=used,
                                    est_index_bytes=est_bytes,
                                    note="optimizer_selected" if used else "optimizer_not_selected",
                                )
                            )
                finally:
                    self._drop_hypo_index(oid)

                estimates_by_cid[cand.candidate_id] = cand_ests
        finally:
            self._reset_session()

        return estimates_by_cid, baseline_costs
