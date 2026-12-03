"""访问方法校正函数 G_t 与多保真度采样校准器（对齐专利步骤 5.1 与 5.2）。

包含两个阶段：
  5.1 访问方法特定校正函数 G_t：
      B_hat(i, q | S) = B(i, q | S) * ρ_t(φ_t(i, q))
      对 What-if 通道与 Proxy 通道的全部初始收益估计统一施加校正，特征 φ_t 对齐专利表 1：
        - B-Tree：选择率、ndistinct、列相关性、order-by 覆盖、连接谓词覆盖
        - GIN：提取键数量、元素基数、posting list 规模、包含模式、recheck 比例
        - GiST/SP-GiST：区间/空间重叠率、边界框质量、谓词选择率、recheck 比例
        - BRIN：列-页相关性、pages_per_range、表规模、块剪枝率

  5.2 多保真度采样校准：
      对每种访问方法 t 选取评分靠前的 top-k 个候选索引，在临时采样表上真实物化，
      测量查询延迟改善 B_obs、索引大小、构建耗时与 INSERT/UPDATE/DELETE 写开销，
      计算分组偏差系数：
        δ_t = median(B_obs / B_hat)   （无可测样本时兜底 δ_t = 1.0）
      并以 B_tilde = δ_t * B_hat 回校该访问方法全部候选索引的收益估计。
"""

import json
import math
import statistics
import time
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from .config import CalibrationConfig
from .models import (
    BenefitEstimate,
    CalibrationResult,
    IndexCandidate,
    Predicate,
    SampleMeasurement,
    TableStats,
    WorkloadQuery,
)
from .sampler import SampleSandbox, rewrite_table_name


# ============================================================
# 5.1 访问方法特定校正函数 G_t（乘性校正 ρ_t(φ_t)）
# ============================================================


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def compute_correction_factor(
    cand: IndexCandidate,
    est: BenefitEstimate,
    catalog: Dict[str, TableStats],
    q_preds: List[Predicate],
) -> Tuple[float, Dict[str, float]]:
    """根据专利表 1 的特征向量 φ_t 计算乘性校正系数 ρ_t(φ_t)。"""
    am = cand.access_method.lower()
    ts = catalog.get(cand.table_name.lower())
    lead_col = cand.columns[0] if cand.columns else ""
    cs = ts.columns.get(lead_col) if ts else None
    relpages = max(ts.relpages if ts else 10_000, 1)
    reltuples = max(ts.reltuples if ts else 100_000, 1)

    feats = dict(est.features)
    sel = est.selectivity if est.selectivity is not None else feats.get("selectivity", 0.05)

    if am == "btree":
        corr = abs(cs.correlation) if (cs and cs.correlation is not None) else 0.0
        ndistinct = float(cs.n_distinct) if cs else 0.0
        order_cover = 1.0 if any(
            p.column == lead_col and p.predicate_kind == "order_by" for p in q_preds
        ) else 0.0
        join_cover = 1.0 if any(
            p.column == lead_col and p.predicate_kind == "join" for p in q_preds
        ) else 0.0

        rho = 1.0
        # 高物理相关列顺序 IO 友好；ORDER BY 覆盖消排序收益往往略高于静态代价差
        if corr >= 0.85:
            rho *= 1.08
        if order_cover > 0:
            rho *= 1.10
        if join_cover > 0:
            rho *= 1.05
        # 低基数单列（非复合索引）实际回表随机 IO 容易偏重
        if cand.expr_kind == "column" and 0 < ndistinct <= 15:
            rho *= 0.85
        rho = _clamp(rho, 0.70, 1.25)

        feats.update(
            {
                "selectivity": sel,
                "ndistinct": ndistinct,
                "correlation": corr,
                "order_by_cover": order_cover,
                "join_cover": join_cover,
            }
        )
        return rho, feats

    if am == "brin":
        corr = abs(cs.correlation) if (cs and cs.correlation is not None) else 0.0
        pages_per_range = feats.get("pages_per_range", 128.0)
        prune_rate = feats.get("block_prune_rate", max(0.0, 1.0 - min(1.0, sel + (1.0 - corr) * 0.85)))

        # 对齐专利说明书示例：列-页相关性低于阈值时取小于 1 的值显著折减
        if corr < 0.7:
            rho = max(0.15, corr * corr)
        else:
            # 高相关大表上优化器对 BRIN 往往偏保守，根据块剪枝率适度补偿
            rho = 0.90 + 0.30 * corr * prune_rate
        rho = _clamp(rho, 0.15, 1.25)

        feats.update(
            {
                "correlation": corr,
                "pages_per_range": pages_per_range,
                "relpages": float(relpages),
                "block_prune_rate": prune_rate,
            }
        )
        return rho, feats

    if am == "gin":
        avg_keys = feats.get("avg_keys_per_row", 3.0)
        elem_card = feats.get("element_cardinality", 100.0)
        posting_scale = feats.get("posting_scale", sel * reltuples)
        is_path_ops = 1.0 if cand.opclass.lower() == "jsonb_path_ops" else 0.0
        recheck = feats.get("recheck_ratio", 0.08)

        # posting list 规模占比过大或 recheck 比例高时折减；jsonb_path_ops 紧凑略优
        posting_frac = posting_scale / float(reltuples)
        rho = 1.0
        if is_path_ops > 0 and recheck < 0.15:
            rho *= 1.06
        rho *= (1.0 - 0.45 * recheck)
        if posting_frac > 0.10:
            rho *= max(0.65, 1.0 - 0.6 * (posting_frac - 0.10))
        if avg_keys > 20.0:
            rho *= 0.92
        rho = _clamp(rho, 0.55, 1.10)

        feats.update(
            {
                "avg_keys_per_row": avg_keys,
                "element_cardinality": elem_card,
                "posting_scale": posting_scale,
                "is_path_ops": is_path_ops,
                "recheck_ratio": recheck,
            }
        )
        return rho, feats

    if am in ("gist", "spgist"):
        overlap = feats.get("overlap_rate", 0.15)
        bbox_q = feats.get("bbox_quality", 1.0 - overlap)
        recheck = feats.get("recheck_ratio", 0.15)

        # 重叠率与假阳性 recheck 越高，实际加速越低于理想值
        base_rho = 0.98 if am == "spgist" else 0.95
        rho = base_rho * (1.0 - 0.35 * overlap) * (1.0 - 0.40 * recheck)
        rho = _clamp(rho, 0.50, 1.02)

        feats.update(
            {
                "overlap_rate": overlap,
                "bbox_quality": bbox_q,
                "selectivity": sel,
                "recheck_ratio": recheck,
            }
        )
        return rho, feats

    # Hash / 其它访问方法兜底
    return 1.0, feats


def apply_method_corrections(
    candidates: List[IndexCandidate],
    estimates_by_cid: Dict[str, List[BenefitEstimate]],
    catalog: Dict[str, TableStats],
    predicates_by_qid: Dict[str, List[Predicate]],
) -> None:
    """对所有候选索引的初始收益施加访问方法校正函数，原地写入 corrected_benefit。"""
    cand_by_id = {c.candidate_id: c for c in candidates}
    for cid, ests in estimates_by_cid.items():
        cand = cand_by_id.get(cid)
        if cand is None:
            continue
        for est in ests:
            q_preds = predicates_by_qid.get(est.qid, [])
            rho, feats = compute_correction_factor(cand, est, catalog, q_preds)
            est.correction_factor = rho
            est.corrected_benefit = est.raw_benefit * rho
            est.features = feats
            # 在采样校准前，calibrated_benefit 默认先等于 corrected_benefit
            est.calibration_delta = 1.0
            est.calibrated_benefit = est.corrected_benefit


# ============================================================
# 5.2 多保真度采样校准器（按访问方法 top-k 物化测量 + δ_t 回校）
# ============================================================


def _inspect_analyzed_plan(plan_node: dict, target_idx: Optional[str]) -> Tuple[bool, float, float]:
    """从 EXPLAIN (ANALYZE, FORMAT JSON) 计划树提取 (是否命中索引, 实际行数, recheck剔除行数)。"""
    if not isinstance(plan_node, dict):
        return False, 0.0, 0.0
    used = bool(target_idx and plan_node.get("Index Name") == target_idx)
    actual_rows = float(plan_node.get("Actual Rows", 0.0)) * float(plan_node.get("Actual Loops", 1.0))
    recheck_removed = float(plan_node.get("Rows Removed by Index Recheck", 0.0)) * float(
        plan_node.get("Actual Loops", 1.0)
    )
    for child in plan_node.get("Plans", []) or []:
        c_used, c_rows, c_rem = _inspect_analyzed_plan(child, target_idx)
        used = used or c_used
        if c_used and not (target_idx and plan_node.get("Index Name") == target_idx):
            actual_rows = max(actual_rows, c_rows)
        recheck_removed += c_rem
    return used, actual_rows, recheck_removed


def _measure_query_exec_ms(
    conn,
    sql: str,
    repeats: int = 2,
    target_idx: Optional[str] = None,
) -> Tuple[Optional[float], bool, float]:
    """在采样表上执行 EXPLAIN (ANALYZE, FORMAT JSON) 多次，返回 (中位毫秒耗时, 命中索引, recheck比例)。"""
    times: List[float] = []
    used_any = False
    recheck_ratio = 0.0

    with conn.cursor() as cur:
        for _ in range(max(repeats, 1)):
            try:
                cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
                raw = cur.fetchone()[0]
                data = json.loads(raw) if isinstance(raw, str) else raw
                exec_ms = float(data[0].get("Execution Time", 0.0))
                used, actual_rows, removed = _inspect_analyzed_plan(data[0]["Plan"], target_idx)
                times.append(exec_ms)
                used_any = used_any or used
                if (actual_rows + removed) > 0:
                    recheck_ratio = max(recheck_ratio, removed / (actual_rows + removed))
            except Exception:
                conn.rollback()
                return None, False, 0.0

    if not times:
        return None, False, 0.0
    return float(statistics.median(times)), used_any, recheck_ratio


def _measure_write_overhead_ms(
    conn,
    sample_table: str,
    update_column: str,
    bench_rows: int = 100,
) -> Tuple[float, float, float]:
    """在 SAVEPOINT 内实测采样表的单次批量 INSERT / UPDATE / DELETE 总耗时 (ms)，测完回滚。"""
    with conn.cursor() as cur:
        try:
            cur.execute("SAVEPOINT _pga_write_bench")

            # INSERT N 行（从采样表自身复制）
            t0 = time.perf_counter()
            cur.execute(
                f"INSERT INTO {sample_table} SELECT * FROM {sample_table} LIMIT %s",
                (bench_rows,),
            )
            ins_ms = (time.perf_counter() - t0) * 1000.0

            # UPDATE N 行（更新目标列为其自身，若为非空列触发索引维护）
            t0 = time.perf_counter()
            cur.execute(
                f"UPDATE {sample_table} SET {update_column} = {update_column} "
                f"WHERE ctid IN (SELECT ctid FROM {sample_table} LIMIT %s)",
                (bench_rows,),
            )
            upd_ms = (time.perf_counter() - t0) * 1000.0

            # DELETE N 行
            t0 = time.perf_counter()
            cur.execute(
                f"DELETE FROM {sample_table} "
                f"WHERE ctid IN (SELECT ctid FROM {sample_table} LIMIT %s)",
                (bench_rows,),
            )
            del_ms = (time.perf_counter() - t0) * 1000.0

            cur.execute("ROLLBACK TO SAVEPOINT _pga_write_bench")
            cur.execute("RELEASE SAVEPOINT _pga_write_bench")
            return ins_ms, upd_ms, del_ms
        except Exception:
            conn.rollback()
            return 0.0, 0.0, 0.0


def _build_sample_index_ddl(cand: IndexCandidate, sample_table: str, sample_idx_name: str) -> str:
    """将候选 DDL 改写为在采样表上建索引的 DDL。"""
    ddl = cand.ddl
    # 替换索引名（CREATE INDEX <old_name> ON ...）
    ddl = ddl.replace(f"CREATE INDEX {cand.candidate_id} ", f"CREATE INDEX {sample_idx_name} ", 1)
    ddl = rewrite_table_name(ddl, cand.table_name, sample_table)
    return ddl


def select_top_k_per_am(
    candidates: List[IndexCandidate],
    estimates_by_cid: Dict[str, List[BenefitEstimate]],
    queries: List[WorkloadQuery],
    top_k: int,
) -> Dict[str, List[IndexCandidate]]:
    """按访问方法分组，各选出校正后收益靠前的 top-k 个候选索引（优先覆盖不同列）。"""
    q_calls = {q.qid: max(q.calls, 1) for q in queries}
    scored_by_am: Dict[str, List[Tuple[float, IndexCandidate]]] = defaultdict(list)

    for c in candidates:
        ests = estimates_by_cid.get(c.candidate_id, [])
        score = sum(e.corrected_benefit * q_calls.get(e.qid, 1) for e in ests)
        if score > 0:
            scored_by_am[c.access_method.lower()].append((score, c))

    selected: Dict[str, List[IndexCandidate]] = {}
    for am, items in scored_by_am.items():
        items.sort(key=lambda x: x[0], reverse=True)
        picked: List[IndexCandidate] = []
        seen_cols = set()
        # 第一轮优先挑不同列以扩大采样代表性（例如 GIN 同时覆盖 JSONB 与数组列）
        for _, cand in items:
            if len(picked) >= top_k:
                break
            col_key = (cand.table_name, cand.columns)
            if col_key not in seen_cols:
                picked.append(cand)
                seen_cols.add(col_key)
        # 不足 top_k 时按评分补齐
        for _, cand in items:
            if len(picked) >= top_k:
                break
            if cand not in picked:
                picked.append(cand)
        selected[am] = picked

    return selected


class MultiFidelityCalibrator:
    """多保真度采样校准器（对齐专利步骤 5.2）。"""

    def __init__(
        self,
        conn,
        sandbox: SampleSandbox,
        catalog: Dict[str, TableStats],
        cfg: type = CalibrationConfig,
    ):
        self.conn = conn
        self.sandbox = sandbox
        self.catalog = catalog
        self.cfg = cfg

    def calibrate(
        self,
        candidates: List[IndexCandidate],
        queries: List[WorkloadQuery],
        estimates_by_cid: Dict[str, List[BenefitEstimate]],
        top_k: Optional[int] = None,
        measure_writes: Optional[bool] = None,
    ) -> CalibrationResult:
        """在采样表上物化每类访问方法的 top-k 候选，计算 δ_t 并回校全部候选估计。"""
        k = top_k if top_k is not None else self.cfg.CALIBRATION_TOP_K
        do_writes = measure_writes if measure_writes is not None else self.cfg.ENABLE_WRITE_MEASUREMENT
        q_by_id = {q.qid: q for q in queries}

        top_by_am = select_top_k_per_am(candidates, estimates_by_cid, queries, top_k=k)
        result = CalibrationResult()

        # 缓存每张采样表上的无索引基线延迟与基准写耗时
        base_query_ms: Dict[Tuple[str, str], float] = {}
        base_write_ms: Dict[Tuple[str, str], Tuple[float, float, float]] = {}

        ratios_by_am: Dict[str, List[float]] = defaultdict(list)

        for am, am_cands in top_by_am.items():
            for idx_num, cand in enumerate(am_cands):
                tname = cand.table_name.lower()
                sname = self.sandbox.ensure_sample(tname)
                srows = self.sandbox.sample_rows_for(tname)
                ts = self.catalog.get(tname)
                full_rows = ts.reltuples if (ts and ts.reltuples > 0) else max(srows, 1)
                scale_factor = float(full_rows) / float(max(srows, 1))

                meas = SampleMeasurement(
                    candidate_id=cand.candidate_id,
                    access_method=am,
                    table_name=tname,
                    sample_rows=srows,
                    full_rows=full_rows,
                    scale_factor=scale_factor,
                )

                ests = estimates_by_cid.get(cand.candidate_id, [])
                target_ests = [
                    e for e in ests
                    if e.corrected_benefit > 0 and e.qid in q_by_id and not q_by_id[e.qid].is_parameterized
                ]
                if not target_ests:
                    result.measurements[cand.candidate_id] = meas
                    continue

                # 1. 确保无索引采样基线耗时已测
                for e in target_ests:
                    bk = (tname, e.qid)
                    if bk not in base_query_ms:
                        rewritten_q = rewrite_table_name(q_by_id[e.qid].sql, tname, sname)
                        ms, _, _ = _measure_query_exec_ms(
                            self.conn, rewritten_q, repeats=self.cfg.CALIBRATION_REPEATS
                        )
                        if ms is not None:
                            base_query_ms[bk] = ms

                lead_col = cand.columns[0] if cand.columns else ""
                if do_writes and lead_col:
                    wk = (tname, lead_col)
                    if wk not in base_write_ms:
                        base_write_ms[wk] = _measure_write_overhead_ms(
                            self.conn, sname, lead_col, self.cfg.WRITE_BENCH_ROWS
                        )

                # 2. 在采样表上真实物化该候选索引
                sample_idx = f"_pga_si_{am}_{idx_num}"
                sample_ddl = _build_sample_index_ddl(cand, sname, sample_idx)

                created = False
                with self.conn.cursor() as cur:
                    try:
                        cur.execute(f"DROP INDEX IF EXISTS {sample_idx}")
                        t0 = time.perf_counter()
                        cur.execute(sample_ddl)
                        meas.build_time_ms_sample = (time.perf_counter() - t0) * 1000.0
                        cur.execute(f"ANALYZE {sname}")
                        cur.execute("SELECT pg_relation_size(%s)", (sample_idx,))
                        sz = cur.fetchone()
                        meas.index_bytes_sample = int(sz[0] or 0) if sz else 0
                        self.conn.commit()
                        created = True
                    except Exception as exc:
                        self.conn.rollback()
                        meas.error = str(exc).splitlines()[0]

                if not created:
                    result.measurements[cand.candidate_id] = meas
                    continue

                # 外推全表大小与构建时间
                if am == "brin":
                    meas.est_full_index_bytes = max(24_576, int(meas.index_bytes_sample * scale_factor))
                    meas.est_full_build_time_ms = meas.build_time_ms_sample * scale_factor
                else:
                    log_factor = math.log2(max(full_rows, 2)) / max(math.log2(max(srows, 2)), 1.0)
                    meas.est_full_index_bytes = int(meas.index_bytes_sample * scale_factor)
                    meas.est_full_build_time_ms = meas.build_time_ms_sample * scale_factor * log_factor

                try:
                    # 3. 测有索引时各适用查询的真实延迟改善 B_obs
                    recheck_samples: List[float] = []
                    for e in target_ests:
                        base_ms = base_query_ms.get((tname, e.qid))
                        if base_ms is None:
                            continue
                        rewritten_q = rewrite_table_name(q_by_id[e.qid].sql, tname, sname)
                        idx_ms, used, r_ratio = _measure_query_exec_ms(
                            self.conn,
                            rewritten_q,
                            repeats=self.cfg.CALIBRATION_REPEATS,
                            target_idx=sample_idx,
                        )
                        if idx_ms is None:
                            continue
                        meas.measured_queries.append(e.qid)
                        recheck_samples.append(r_ratio)

                        # 若采样表优化器选中了索引，按采样比例换算全表等效延迟改善 (ms)
                        obs_sample_gain = max(0.0, base_ms - idx_ms)
                        b_obs = obs_sample_gain * scale_factor
                        meas.query_obs_benefits[e.qid] = b_obs

                        if e.corrected_benefit > 0 and (used or obs_sample_gain > 0):
                            ratio = b_obs / e.corrected_benefit
                            meas.query_ratios[e.qid] = ratio
                            if ratio > 0:
                                ratios_by_am[am].append(ratio)

                    if recheck_samples:
                        meas.recheck_ratio = float(statistics.mean(recheck_samples))

                    # 4. 测量有索引时的单行写开销增量
                    if do_writes and lead_col:
                        b_ins, b_upd, b_del = base_write_ms.get((tname, lead_col), (0.0, 0.0, 0.0))
                        i_ins, i_upd, i_del = _measure_write_overhead_ms(
                            self.conn, sname, lead_col, self.cfg.WRITE_BENCH_ROWS
                        )
                        n_rows = float(max(self.cfg.WRITE_BENCH_ROWS, 1))
                        meas.c_ins_ms = max(0.0, i_ins - b_ins) / n_rows
                        meas.c_upd_ms = max(0.0, i_upd - b_upd) / n_rows
                        meas.c_del_ms = max(0.0, i_del - b_del) / n_rows
                finally:
                    with self.conn.cursor() as cur:
                        try:
                            cur.execute(f"DROP INDEX IF EXISTS {sample_idx}")
                            self.conn.commit()
                        except Exception:
                            self.conn.rollback()

                result.measurements[cand.candidate_id] = meas

        # 5. 计算每类访问方法的分组偏差系数 δ_t = median(B_obs / B_hat)，无可测候选时 δ_t = 1.0
        all_ams = sorted({c.access_method.lower() for c in candidates})
        for am in all_ams:
            rs = ratios_by_am.get(am, [])
            if rs:
                result.delta_by_am[am] = float(statistics.median(rs))
                result.sample_count_by_am[am] = len(rs)
            else:
                result.delta_by_am[am] = 1.0
                result.sample_count_by_am[am] = 0

        # 6. 用 B_tilde = δ_t * B_hat 回校全部候选（含未被抽进 top-k 的候选）
        cand_by_id = {c.candidate_id: c for c in candidates}
        for cid, ests in estimates_by_cid.items():
            cand = cand_by_id.get(cid)
            if cand is None:
                continue
            am = cand.access_method.lower()
            delta = result.delta_by_am.get(am, 1.0)
            meas = result.measurements.get(cid)
            for est in ests:
                est.calibration_delta = delta
                est.calibrated_benefit = delta * est.corrected_benefit
                if meas is not None and meas.est_full_index_bytes > 0:
                    est.est_index_bytes = meas.est_full_index_bytes

        result.sample_rows_by_table = self.sandbox.sample_rows_by_table
        return result
