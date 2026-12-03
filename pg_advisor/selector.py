"""多维代价模型与预算约束贪心选择器（对齐专利步骤 6）。

多维代价模型（权利要求 6）：
  C_total(i, W) = α · C_storage(i) + β · C_build(i) + γ · C_maint(i, W)
  其中：
    C_maint(i, W) = λ_ins · C_ins(i) + λ_upd · C_upd(i) + λ_del · C_del(i)

统一边际评分与贪心选择（权利要求 7）：
  G(i | S) = Σ_q freq(q) · A(i, q) · B_tilde(i, q | S)
  - 常规模式：Score(i | S) = G(i | S) - C_total(i, W)
  - 严格预算模式：在满足剩余预算且 G(i | S) > C_total(i, W) 的候选中，
      Score_ratio(i | S) = G(i | S) / (1 + C_total(i, W))
  每轮选取评分最高且为正的候选 i* 加入 S，更新剩余候选对 S U {i*} 的边际收益，
  直至预算耗尽、达到索引数量上限或无正分候选索引，输出最终异构索引集合、目标查询与推荐理由。
"""

import statistics
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

from .config import SelectionConfig
from .models import (
    BenefitEstimate,
    CalibrationResult,
    IndexCandidate,
    MultiDimCost,
    Predicate,
    SelectedIndex,
    SelectionResult,
    TableStats,
    WorkloadQuery,
    WorkloadWriteProfile,
)
from .proxy_estimator import estimate_proxy_index_bytes
from .relevance import RelevanceMatrix


def _fetch_table_write_counts(conn, table_name: str) -> Optional[Tuple[int, int, int, float]]:
    """从 pg_stat_user_tables 获取 (n_tup_ins, n_tup_upd, n_tup_del, elapsed_seconds)。"""
    sql = """
        SELECT
            s.n_tup_ins,
            s.n_tup_upd,
            s.n_tup_del,
            EXTRACT(
                EPOCH FROM (
                    NOW() - COALESCE(
                        (SELECT d.stats_reset
                           FROM pg_stat_database d
                          WHERE d.datname = current_database()),
                        pg_postmaster_start_time()
                    )
                )
            ) AS elapsed_seconds
        FROM pg_stat_user_tables s
        WHERE s.relname = %s
        LIMIT 1;
    """
    with conn.cursor() as cur:
        cur.execute(sql, (table_name,))
        row = cur.fetchone()
    if row is None:
        return None
    return (
        int(row[0] or 0),
        int(row[1] or 0),
        int(row[2] or 0),
        float(row[3] or 0.0),
    )


# ============================================================
# 1. 工作负载写频率 Profile 构建
# ============================================================


def build_write_profiles(
    conn,
    tables: List[str],
    preset: Optional[str] = None,
    lambda_ins: Optional[float] = None,
    lambda_upd: Optional[float] = None,
    lambda_del: Optional[float] = None,
    eval_window_sec: float = SelectionConfig.DEFAULT_EVAL_WINDOW_SEC,
) -> Dict[str, WorkloadWriteProfile]:
    """构建每张表的写频率 Profile（支持预设、手动覆盖或从 pg_stat_user_tables 读取）。"""
    profiles: Dict[str, WorkloadWriteProfile] = {}

    if preset and preset in SelectionConfig.WRITE_PRESETS:
        p_ins, p_upd, p_del = SelectionConfig.WRITE_PRESETS[preset]
        for t in tables:
            profiles[t.lower()] = WorkloadWriteProfile(
                table_name=t.lower(),
                lambda_ins=lambda_ins if lambda_ins is not None else p_ins,
                lambda_upd=lambda_upd if lambda_upd is not None else p_upd,
                lambda_del=lambda_del if lambda_del is not None else p_del,
            )
        return profiles

    for t in tables:
        tkey = t.lower()
        ws = _fetch_table_write_counts(conn, tkey) if conn is not None else None
        if ws is not None and ws[3] > 0:
            n_ins, n_upd, n_del, elapsed = ws
            scale = eval_window_sec / elapsed
            auto_ins = n_ins * scale
            auto_upd = n_upd * scale
            auto_del = n_del * scale
        else:
            auto_ins, auto_upd, auto_del = 0.0, 0.0, 0.0

        profiles[tkey] = WorkloadWriteProfile(
            table_name=tkey,
            lambda_ins=lambda_ins if lambda_ins is not None else auto_ins,
            lambda_upd=lambda_upd if lambda_upd is not None else auto_upd,
            lambda_del=lambda_del if lambda_del is not None else auto_del,
        )
    return profiles


# ============================================================
# 2. 多维代价模型 C_total(i, W)
# ============================================================


def _aggregate_am_empirical_rates(
    calibration: Optional[CalibrationResult],
) -> Tuple[Dict[str, float], Dict[str, Tuple[float, float, float, float]]]:
    """从采样物化实测中聚合每种访问方法的平均构建速度 (ms/MB) 与平均单行写开销。"""
    build_rates_raw: Dict[str, List[float]] = defaultdict(list)
    write_rates_raw: Dict[str, List[Tuple[float, float, float, float]]] = defaultdict(list)

    if calibration is not None:
        for meas in calibration.measurements.values():
            if meas.error:
                continue
            am = meas.access_method.lower()
            mb = meas.est_full_index_bytes / (1024.0 * 1024.0)
            if mb > 0 and meas.est_full_build_time_ms > 0:
                build_rates_raw[am].append(meas.est_full_build_time_ms / mb)
            if meas.c_ins_ms > 0 or meas.c_upd_ms > 0 or meas.c_del_ms > 0:
                write_rates_raw[am].append((meas.c_ins_ms, meas.c_upd_ms, meas.c_del_ms, max(mb, 1.0)))

    build_ms_per_mb: Dict[str, float] = {}
    for am, vals in build_rates_raw.items():
        build_ms_per_mb[am] = float(statistics.median(vals))

    write_by_am: Dict[str, Tuple[float, float, float, float]] = {}
    for am, triples in write_rates_raw.items():
        avg_ins = float(statistics.mean(x[0] for x in triples))
        avg_upd = float(statistics.mean(x[1] for x in triples))
        avg_del = float(statistics.mean(x[2] for x in triples))
        avg_mb = float(statistics.mean(x[3] for x in triples))
        write_by_am[am] = (avg_ins, avg_upd, avg_del, avg_mb)

    return build_ms_per_mb, write_by_am


def estimate_multidim_costs(
    candidates: List[IndexCandidate],
    estimates_by_cid: Dict[str, List[BenefitEstimate]],
    calibration: Optional[CalibrationResult],
    catalog: Dict[str, TableStats],
    write_profiles: Dict[str, WorkloadWriteProfile],
    alpha: float = SelectionConfig.ALPHA_STORAGE,
    beta: float = SelectionConfig.BETA_BUILD,
    gamma: float = SelectionConfig.GAMMA_MAINT,
    cfg: type = SelectionConfig,
) -> Dict[str, MultiDimCost]:
    """为所有候选索引计算多维代价 C_total = α·C_storage + β·C_build + γ·C_maint。"""
    build_ms_per_mb, write_by_am = _aggregate_am_empirical_rates(calibration)
    measurements = calibration.measurements if calibration is not None else {}

    out: Dict[str, MultiDimCost] = {}
    for cand in candidates:
        am = cand.access_method.lower()
        tname = cand.table_name.lower()
        ts = catalog.get(tname)
        lead_col = cand.columns[0] if cand.columns else ""
        cs = ts.columns.get(lead_col) if ts else None
        ests = estimates_by_cid.get(cand.candidate_id, [])
        meas = measurements.get(cand.candidate_id)

        # ---- 1. 存储代价 C_storage ----
        if meas is not None and not meas.error and meas.est_full_index_bytes > 0:
            storage_bytes = meas.est_full_index_bytes
        else:
            est_b = max((e.est_index_bytes for e in ests), default=0)
            if est_b > 0:
                storage_bytes = est_b
            else:
                storage_bytes = estimate_proxy_index_bytes(cand, ts, cs)
        storage_mb = storage_bytes / (1024.0 * 1024.0)
        c_storage = storage_mb

        # ---- 2. 构建代价 C_build ----
        if meas is not None and not meas.error and meas.est_full_build_time_ms > 0:
            build_time_ms = meas.est_full_build_time_ms
        else:
            rate = build_ms_per_mb.get(am, cfg.FALLBACK_BUILD_MS_PER_MB.get(am, 30.0))
            build_time_ms = max(100.0, storage_mb * rate)
        c_build = build_time_ms / 1000.0  # 秒

        # ---- 3. 写维护代价 C_maint = λ_ins·C_ins + λ_upd·C_upd + λ_del·C_del ----
        # 部分索引仅覆盖满足 WHERE 谓词的行，按非空比例折算写维护开销
        partial_factor = 1.0
        if cand.partial_predicate and cs is not None:
            if "is not null" in cand.partial_predicate.lower():
                partial_factor = max(0.05, 1.0 - cs.null_frac)
            else:
                partial_factor = 0.25

        if meas is not None and not meas.error and (
            meas.c_ins_ms > 0 or meas.c_upd_ms > 0 or meas.c_del_ms > 0
        ):
            c_ins = meas.c_ins_ms
            c_upd = meas.c_upd_ms
            c_del = meas.c_del_ms
        elif am in write_by_am:
            avg_ins, avg_upd, avg_del, avg_mb = write_by_am[am]
            # 同访问方法内按索引相对大小温和缩放（0.5x ~ 2.0x）
            size_scale = max(0.5, min(2.0, (max(storage_mb, 1.0) / max(avg_mb, 1.0)) ** 0.5))
            c_ins = avg_ins * size_scale * partial_factor
            c_upd = avg_upd * size_scale * partial_factor
            c_del = avg_del * size_scale * partial_factor
        else:
            w_amp = SelectionConfig.get_write_amplification(am)
            base_w = cfg.FALLBACK_BASE_WRITE_MS_PER_ROW * w_amp * partial_factor
            c_ins = base_w
            c_upd = base_w * 0.8
            c_del = base_w * 0.2

        wp = write_profiles.get(tname, WorkloadWriteProfile(table_name=tname))
        c_maint = wp.lambda_ins * c_ins + wp.lambda_upd * c_upd + wp.lambda_del * c_del

        # ---- 4. 综合多维总代价 ----
        c_total = alpha * c_storage + beta * c_build + gamma * c_maint

        out[cand.candidate_id] = MultiDimCost(
            storage_bytes=int(storage_bytes),
            storage_mb=storage_mb,
            c_storage=c_storage,
            build_time_ms=build_time_ms,
            c_build=c_build,
            c_ins_ms=c_ins,
            c_upd_ms=c_upd,
            c_del_ms=c_del,
            c_maint=c_maint,
            c_total=c_total,
        )

    return out


# ============================================================
# 3. 统一边际评分与迭代贪心选择器（对齐专利步骤 6.1 & 6.2）
# ============================================================


def _predicate_signature(cand: IndexCandidate) -> Tuple[str, Tuple[str, ...], str]:
    """提取候选索引所覆盖的主谓词签名，用于识别同类/同列替代竞争。"""
    return (cand.table_name.lower(), tuple(c.lower() for c in cand.columns), cand.field_path.lower())


def _is_competing_on_same_predicate(c1: IndexCandidate, c2: IndexCandidate) -> bool:
    """判断两个候选是否覆盖同一列/表达式谓词（例如 B-Tree vs BRIN、jsonb_path_ops vs jsonb_ops、GiST vs SP-GiST）。"""
    if c1.table_name.lower() != c2.table_name.lower():
        return False
    if c1.field_path.lower() != c2.field_path.lower():
        return False
    # 完全相同列集合，或单列 vs 同前导列复合索引
    if c1.columns == c2.columns:
        return True
    if c1.columns and c2.columns and c1.columns[0] == c2.columns[0]:
        return True
    return False


class GreedyIndexSelector:
    """基于统一边际评分的预算约束贪心选择器。"""

    def __init__(
        self,
        cfg: type = SelectionConfig,
        whatif_estimator=None,
    ):
        self.cfg = cfg
        # 可选：传入 HypoPGWhatIfEstimator 以在贪心循环中对 What-if 候选执行真实 S U {i*} 重算
        self.whatif_estimator = whatif_estimator

    def select(
        self,
        candidates: List[IndexCandidate],
        queries: List[WorkloadQuery],
        matrix: RelevanceMatrix,
        estimates_by_cid: Dict[str, List[BenefitEstimate]],
        costs_by_cid: Dict[str, MultiDimCost],
        storage_budget_mb: Optional[float] = None,
        max_indexes: Optional[int] = None,
        strict_budget: Optional[bool] = None,
    ) -> SelectionResult:
        """执行贪心选择循环，输出最终异构索引集合与跳过原因。"""
        q_by_id = {q.qid: q for q in queries}
        cand_by_id = {c.candidate_id: c for c in candidates}

        budget_bytes: Optional[int] = (
            int(storage_budget_mb * 1024 * 1024) if storage_budget_mb is not None else None
        )
        use_ratio_score = (
            strict_budget
            if strict_budget is not None
            else (budget_bytes is not None or max_indexes is not None)
        )

        # 初始化当前边际校准收益表：cur_benefit[cid][qid] = B_tilde(cid, qid | S)
        cur_benefit: Dict[str, Dict[str, float]] = {}
        # 记录每个 (cid, qid) 的 (rho, delta)，用于 What-if 真实重算后立即应用相同校准系数
        cal_factors: Dict[Tuple[str, str], Tuple[float, float]] = {}
        # 估计每条查询在无索引下的等效基准耗时 (ms)，用于跨通道多条件组合查询的残差衰减
        query_base_ms: Dict[str, float] = {}

        for cid, ests in estimates_by_cid.items():
            cur_benefit[cid] = {}
            for e in ests:
                cur_benefit[cid][e.qid] = max(0.0, e.calibrated_benefit)
                cal_factors[(cid, e.qid)] = (e.correction_factor, e.calibration_delta)
                # 以最大单索引校准收益 / 0.85 作为该查询无索引基准耗时下界估计
                if e.calibrated_benefit > 0:
                    est_q_ms = e.calibrated_benefit / 0.85
                    if est_q_ms > query_base_ms.get(e.qid, 0.0):
                        query_base_ms[e.qid] = est_q_ms

        remaining_ids: Set[str] = {c.candidate_id for c in candidates}
        selected_cands: List[IndexCandidate] = []
        selected_rows: List[SelectedIndex] = []
        used_bytes = 0
        total_benefit_ms = 0.0
        total_build_ms = 0.0
        total_maint_ms = 0.0

        step = 0
        while remaining_ids:
            if max_indexes is not None and len(selected_rows) >= max_indexes:
                break

            best_score = -1.0
            best_cid: Optional[str] = None
            best_gain = 0.0
            best_qids: List[str] = []

            for cid in sorted(remaining_ids):
                cand = cand_by_id[cid]
                cost = costs_by_cid[cid]

                # 预算硬约束检查
                if budget_bytes is not None and (used_bytes + cost.storage_bytes) > budget_bytes:
                    continue

                q_map = cur_benefit.get(cid, {})
                gain = 0.0
                hit_qids: List[str] = []
                for qid, b_ms in q_map.items():
                    if b_ms <= 0.0 or matrix.get(cid, qid) == 0:
                        continue
                    freq = max(q_by_id[qid].calls, 1) if qid in q_by_id else 1
                    gain += freq * b_ms
                    hit_qids.append(qid)

                if gain < self.cfg.MIN_MARGINAL_BENEFIT_MS:
                    continue

                net_score = gain - cost.c_total
                if net_score <= 0.0:
                    continue

                if use_ratio_score:
                    # 专利权利要求 7：预算严格时采用 Score_ratio = 收益 / (1 + C_total)
                    score = gain / (1.0 + cost.c_total)
                else:
                    # 常规模式：Score(i | S) = Σ freq(q)·A(i,q)·B_tilde(i,q|S) - C_total(i, W)
                    score = net_score

                if score > best_score:
                    best_score = score
                    best_cid = cid
                    best_gain = gain
                    best_qids = hit_qids

            if best_cid is None:
                break

            step += 1
            chosen = cand_by_id[best_cid]
            chosen_cost = costs_by_cid[best_cid]
            chosen_q_gains = dict(cur_benefit.get(best_cid, {}))

            mode_label = "性价比" if use_ratio_score else "净收益"
            reason = (
                f"第{step}轮入选（{mode_label}最优）：{chosen.reason}；"
                f"覆盖 {len(best_qids)} 条查询（{','.join(best_qids)}），"
                f"边际校准收益 +{best_gain:.1f}ms，"
                f"三维代价 {chosen_cost.c_total:.1f}"
                f"（存储 {chosen_cost.storage_mb:.1f}MB / 构建 {chosen_cost.c_build:.1f}s / 写维护 {chosen_cost.c_maint:.1f}ms）"
            )

            selected_rows.append(
                SelectedIndex(
                    step=step,
                    candidate=chosen,
                    marginal_benefit_ms=best_gain,
                    cost=chosen_cost,
                    score=best_score,
                    target_queries=best_qids,
                    reason=reason,
                )
            )
            selected_cands.append(chosen)
            remaining_ids.remove(best_cid)
            used_bytes += chosen_cost.storage_bytes
            total_benefit_ms += best_gain
            total_build_ms += chosen_cost.build_time_ms
            total_maint_ms += chosen_cost.c_maint

            # ---- 更新剩余候选相对于新集合 S' = S U {chosen} 的边际收益 ----
            self._update_marginal_benefits(
                chosen=chosen,
                chosen_q_gains=chosen_q_gains,
                selected_cands=selected_cands,
                remaining_ids=remaining_ids,
                cand_by_id=cand_by_id,
                queries=queries,
                matrix=matrix,
                cur_benefit=cur_benefit,
                cal_factors=cal_factors,
                query_base_ms=query_base_ms,
            )

        # 整理未入选候选的跳过理由
        skipped: List[Tuple[IndexCandidate, str]] = []
        for cid in sorted(remaining_ids):
            cand = cand_by_id[cid]
            cost = costs_by_cid[cid]
            gain = sum(
                (max(q_by_id[qid].calls, 1) if qid in q_by_id else 1) * b
                for qid, b in cur_benefit.get(cid, {}).items()
                if b > 0 and matrix.get(cid, qid) == 1
            )
            if max_indexes is not None and len(selected_rows) >= max_indexes and gain > cost.c_total:
                why = f"已达最大索引数上限 ({max_indexes})"
            elif budget_bytes is not None and (used_bytes + cost.storage_bytes) > budget_bytes:
                rem_mb = max(0.0, (budget_bytes - used_bytes) / (1024.0 * 1024.0))
                why = f"超出剩余存储预算（需 {cost.storage_mb:.1f}MB，剩余 {rem_mb:.1f}MB）"
            elif gain < self.cfg.MIN_MARGINAL_BENEFIT_MS:
                why = "已被已选索引覆盖（剩余边际收益 ≈ 0）"
            else:
                why = f"净收益为负（边际收益 {gain:.1f}ms ≤ 三维代价 {cost.c_total:.1f}）"
            skipped.append((cand, why))

        return SelectionResult(
            selected=selected_rows,
            skipped=skipped,
            total_benefit_ms=total_benefit_ms,
            total_storage_bytes=used_bytes,
            total_build_time_ms=total_build_ms,
            total_maint_cost_ms=total_maint_ms,
            storage_budget_bytes=budget_bytes,
            max_indexes=max_indexes,
            strict_budget_mode=use_ratio_score,
        )

    def _update_marginal_benefits(
        self,
        chosen: IndexCandidate,
        chosen_q_gains: Dict[str, float],
        selected_cands: List[IndexCandidate],
        remaining_ids: Set[str],
        cand_by_id: Dict[str, IndexCandidate],
        queries: List[WorkloadQuery],
        matrix: RelevanceMatrix,
        cur_benefit: Dict[str, Dict[str, float]],
        cal_factors: Dict[Tuple[str, str], Tuple[float, float]],
        query_base_ms: Dict[str, float],
    ) -> None:
        """选入 chosen 后，更新剩余候选对受影响查询的边际收益 B_tilde(j, q | S')。"""
        affected_qids = {qid for qid, g in chosen_q_gains.items() if g > 0}
        if not affected_qids:
            return

        # 1. 若有 HypoPG 估计器且 chosen 支持 what-if，对与 affected_qids 重叠的剩余 what-if 候选做精确重算
        recomputed_whatif: Set[str] = set()
        if self.whatif_estimator is not None and chosen.supported_by_what_if:
            need_recompute = [
                cand_by_id[cid]
                for cid in remaining_ids
                if cand_by_id[cid].supported_by_what_if
                and (set(matrix.queries_for(cid)) & affected_qids)
            ]
            if need_recompute:
                affected_queries = [q for q in queries if q.qid in affected_qids]
                new_ests, _ = self.whatif_estimator.estimate_all(
                    candidates=need_recompute,
                    queries=affected_queries,
                    matrix=matrix,
                    selected=selected_cands,
                )
                for cid, ests in new_ests.items():
                    recomputed_whatif.add(cid)
                    cand = cand_by_id[cid]
                    same_pred = _is_competing_on_same_predicate(chosen, cand)
                    for e in ests:
                        rho, delta = cal_factors.get((cid, e.qid), (1.0, 1.0))
                        recomputed = max(0.0, e.raw_benefit * rho * delta)
                        if same_pred:
                            # 同列替代竞争（如 BRIN 已选后的同列 B-Tree）受校准后真实增量上限约束，
                            # 防止优化器对 BRIN 的未校准保守偏差导致同列重复建索引
                            old_b = cur_benefit[cid].get(e.qid, 0.0)
                            chosen_b = chosen_q_gains.get(e.qid, 0.0)
                            recomputed = min(recomputed, max(0.0, old_b - chosen_b))
                        cur_benefit[cid][e.qid] = recomputed

        # 2. 对 Proxy 候选及跨通道候选做谓词级去重 + 多条件组合残差衰减
        for cid in remaining_ids:
            if cid in recomputed_whatif:
                continue
            cand = cand_by_id[cid]
            q_map = cur_benefit.get(cid, {})
            same_pred = _is_competing_on_same_predicate(chosen, cand)

            for qid in affected_qids:
                old_b = q_map.get(qid, 0.0)
                if old_b <= 0.0:
                    continue
                chosen_b = chosen_q_gains.get(qid, 0.0)
                if same_pred:
                    # 同列/同谓词替代竞争（如 B-Tree vs BRIN、jsonb_ops vs jsonb_path_ops、GiST vs SP-GiST）
                    # 仅保留超出已选索引的边际增量，避免重复计数
                    q_map[qid] = max(0.0, old_b - chosen_b)
                else:
                    # 不同谓词的异构组合查询（如 Q19 / Q20）：按剩余未加速耗时比例衰减
                    q_total = max(query_base_ms.get(qid, chosen_b), chosen_b, 1.0)
                    residual_frac = max(0.15, 1.0 - min(0.85, chosen_b / q_total))
                    q_map[qid] = old_b * residual_frac

        # 更新受影响查询的剩余基准耗时
        for qid in affected_qids:
            chosen_b = chosen_q_gains.get(qid, 0.0)
            if qid in query_base_ms:
                query_base_ms[qid] = max(1.0, query_base_ms[qid] - chosen_b)
