"""6 步异构索引自动推荐闭环流水线。

封装为统一可复用 API，供 CLI (main.py) 与外部评测框架直接调用。
"""

from dataclasses import dataclass
from typing import Dict, List, Optional

from .calibrator import MultiFidelityCalibrator, apply_method_corrections
from .candidate_gen import CandidateGenerator
from .catalog import load_table_stats
from .config import CalibrationConfig, SelectionConfig
from .extractor import extract_predicates, extract_tables_from_sql
from .models import (
    BenefitEstimate,
    CalibrationResult,
    IndexCandidate,
    MultiDimCost,
    Predicate,
    SelectionResult,
    TableStats,
    WorkloadQuery,
    WorkloadWriteProfile,
)
from .proxy_estimator import TypeAwareProxyEstimator
from .relevance import RelevanceMatrix, build_relevance_matrix
from .sampler import SampleSandbox
from .selector import (
    GreedyIndexSelector,
    build_write_profiles,
    estimate_multidim_costs,
)
from .whatif import HypoPGWhatIfEstimator


@dataclass
class RecommendationBundle:
    """单次异构索引推荐全流程的结构化产物。"""
    tables: List[str]
    queries: List[WorkloadQuery]
    catalog: Dict[str, TableStats]
    predicates: List[Predicate]
    candidates: List[IndexCandidate]
    matrix: RelevanceMatrix
    estimates_by_cid: Dict[str, List[BenefitEstimate]]
    calibration: Optional[CalibrationResult]
    write_profiles: Dict[str, WorkloadWriteProfile]
    costs_by_cid: Dict[str, MultiDimCost]
    selection: SelectionResult


def recommend_indexes(
    conn,
    queries: List[WorkloadQuery],
    *,
    ignore_existing: bool = False,
    all_proxy: bool = False,
    enable_calibration: bool = True,
    sample_percent: float = CalibrationConfig.SAMPLE_PERCENT,
    calib_top_k: int = CalibrationConfig.CALIBRATION_TOP_K,
    storage_budget_mb: Optional[float] = None,
    max_indexes: Optional[int] = None,
    write_profile: Optional[str] = None,
    lambda_ins: Optional[float] = None,
    lambda_upd: Optional[float] = None,
    lambda_del: Optional[float] = None,
    alpha: float = SelectionConfig.ALPHA_STORAGE,
    beta: float = SelectionConfig.BETA_BUILD,
    gamma: float = SelectionConfig.GAMMA_MAINT,
    verbose: bool = False,
) -> RecommendationBundle:
    """对给定查询工作负载执行完整 6 步异构索引推荐。"""
    tables = sorted({t for q in queries for t in extract_tables_from_sql(q.sql)})
    if verbose:
        print(f"[2/6] 采集元数据 ({', '.join(tables)}) 并执行 AST 谓词提取...")
    catalog = load_table_stats(conn, tables)

    all_preds: List[Predicate] = []
    preds_by_qid: Dict[str, List[Predicate]] = {}
    for q in queries:
        q_preds = extract_predicates(q, catalog)
        preds_by_qid[q.qid] = q_preds
        all_preds.extend(q_preds)
    if verbose:
        print(f"  ✓ 共提取 {len(all_preds)} 条结构化谓词/排序/连接访问")

    if verbose:
        print("[3/6] 生成异构候选索引并执行四要素语义剪枝...")
    cap_matrix = {} if all_proxy else None
    candidates = CandidateGenerator(capability_matrix=cap_matrix).generate(all_preds, catalog)
    matrix = build_relevance_matrix(candidates, queries, preds_by_qid)
    if verbose:
        print(
            f"  ✓ 生成 {len(candidates)} 个候选索引；"
            f"剪枝后保留 {matrix.kept_pairs}/{matrix.total_pairs} 个 (候选, 查询) 对"
        )

    mode_notes = []
    if ignore_existing:
        mode_notes.append("隐藏现有物理索引")
    if all_proxy:
        mode_notes.append("全代理模式")
    note_str = f"（{'，'.join(mode_notes)}）" if mode_notes else ""

    with SampleSandbox(
        conn,
        catalog=catalog,
        sample_percent=sample_percent,
    ) as sandbox:
        if verbose:
            print(f"[4/6] 执行 What-if / Proxy 分流估计与访问方法校正 G_t{note_str}...")
        proxy_est = TypeAwareProxyEstimator(
            sandbox=sandbox,
            catalog=catalog,
            predicates_by_qid=preds_by_qid,
        )
        estimator = HypoPGWhatIfEstimator(
            conn, catalog=catalog, ignore_existing=ignore_existing
        )
        estimates_by_cid, _ = estimator.estimate_all(
            candidates=candidates,
            queries=queries,
            matrix=matrix,
            proxy_estimator=proxy_est,
        )
        apply_method_corrections(candidates, estimates_by_cid, catalog, preds_by_qid)

        calibration: Optional[CalibrationResult] = None
        if enable_calibration:
            if verbose:
                print(
                    f"[5/6] 多保真度采样校准 (sample={sample_percent}%, "
                    f"top_k={calib_top_k}/访问方法)..."
                )
            calibrator = MultiFidelityCalibrator(conn, sandbox=sandbox, catalog=catalog)
            calibration = calibrator.calibrate(
                candidates=candidates,
                queries=queries,
                estimates_by_cid=estimates_by_cid,
                top_k=calib_top_k,
            )
        elif verbose:
            print("[5/6] 已跳过采样校准 (--no-calibrate)")

    if verbose:
        print("[6/6] 构建多维代价模型并执行预算约束贪心选择...")
    write_profiles = build_write_profiles(
        conn=conn,
        tables=tables,
        preset=write_profile,
        lambda_ins=lambda_ins,
        lambda_upd=lambda_upd,
        lambda_del=lambda_del,
    )
    costs_by_cid = estimate_multidim_costs(
        candidates=candidates,
        estimates_by_cid=estimates_by_cid,
        calibration=calibration,
        catalog=catalog,
        write_profiles=write_profiles,
        alpha=alpha,
        beta=beta,
        gamma=gamma,
    )
    selector = GreedyIndexSelector(
        whatif_estimator=None if all_proxy else estimator,
    )
    selection = selector.select(
        candidates=candidates,
        queries=queries,
        matrix=matrix,
        estimates_by_cid=estimates_by_cid,
        costs_by_cid=costs_by_cid,
        storage_budget_mb=storage_budget_mb,
        max_indexes=max_indexes,
    )

    return RecommendationBundle(
        tables=tables,
        queries=queries,
        catalog=catalog,
        predicates=all_preds,
        candidates=candidates,
        matrix=matrix,
        estimates_by_cid=estimates_by_cid,
        calibration=calibration,
        write_profiles=write_profiles,
        costs_by_cid=costs_by_cid,
        selection=selection,
    )
