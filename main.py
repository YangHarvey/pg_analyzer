"""
入口：demo（造数 + workload + 分析）与 analyze（仅基于 pg_stat_statements 分析）。

Analyze 流程：
  1. 拉取 pg_stat_statements → QueryStat 列表
  2. 从每条 SQL 提取 FieldAccess（含 has_containment、operator）
  3. 聚合得到 HotspotField（写入 hotspot_fields 表）
  4. 对每张相关表拉取写统计；对每个字段估计出现率
  5. Cost Model 计算 FieldDecision + 索引推荐（写入 field_decisions 表）
  6. 输出索引推荐报告
"""

import argparse
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from calibrator import MultiFidelityCalibrator, apply_method_corrections
from candidate_gen import CandidateGenerator
from catalog import load_table_stats
from collector import fetch_query_stats
from config import Config
from cost_model import compute_decisions
from db import get_conn
from demo import (
    bench_row_count,
    ensure_bench_table,
    reset_pg_stat,
    run_workload,
)
from extractor import (
    extract_field_accesses,
    extract_predicates,
    extract_tables_from_sql,
)
from index_advisor import generate_column_ddl, generate_ddl, generate_ddl_jsonb
from models import (
    BenefitEstimate,
    CalibrationResult,
    FieldAccess,
    FieldDecision,
    HotspotField,
    IndexCandidate,
    MultiDimCost,
    Predicate,
    QueryStat,
    SelectionResult,
    WorkloadQuery,
    WorkloadWriteProfile,
    WriteStats,
)
from presence import estimate_presence_rate
from proxy_estimator import TypeAwareProxyEstimator
from relevance import RelevanceMatrix, build_relevance_matrix
from repo import save_decisions, save_hotspots
from sampler import SampleSandbox
from scorer import aggregate, to_hotspot_fields
from selector import GreedyIndexSelector, build_write_profiles, estimate_multidim_costs
from whatif import HypoPGWhatIfEstimator
from workload import load_workload_from_pgss, load_workload_from_sql_file
from writeload import fetch_write_stats


FieldKey = Tuple[str, str, str]  # (table, base_column, field_path)


def _apply_schema(conn) -> None:
    """执行 schema.sql（扩展与结果表）。"""
    schema_path = Path(__file__).resolve().parent / "schema.sql"
    sql_text = schema_path.read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(sql_text)
    conn.commit()


def _print_hotspots(rows: List[HotspotField], topk: int) -> None:
    print("\n[Hotspots]")
    if not rows:
        print("  (空)")
        return
    for h in rows[:topk]:
        if h.field_path:
            label = f"{h.table_name}.{h.base_column}.{h.field_path}"
        else:
            label = f"{h.table_name}.{h.base_column}"
        print(
            f"  {label:40s}  calls={h.total_calls:<6d}  "
            f"score={h.score:.4f}  op={h.operator:4s}  {h.status}"
        )


def _generate_ddl_for_decision(d: FieldDecision) -> str:
    """顶层列走列索引；嵌套路径走复合类型或 JSONB 表达式索引。"""
    if not d.field_path:
        return generate_column_ddl(
            d.table_name, d.base_column, d.index_type, d.operator, d.field_type
        )
    if d.operator in ('@>', '&&', '<@', '?', '?|', '?&', '@?'):
        return generate_ddl_jsonb(d.table_name, d.base_column, d.field_path, d.index_type)
    return generate_ddl(
        d.table_name, d.base_column, d.field_path, d.index_type, d.operator
    )


def _lookup_column_type(conn, table_name: str, column_name: str) -> str:
    """读取顶层列的 format_type，供索引类型决策使用。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT format_type(a.atttypid, a.atttypmod)
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = %s
              AND a.attname = %s
              AND a.attnum > 0
              AND NOT a.attisdropped
              AND n.nspname = 'public'
            LIMIT 1
            """,
            (table_name, column_name),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] else ""


def _fill_column_types(conn, hotspots: List[HotspotField]) -> None:
    """给顶层列（以及 JSONB 列上的路径）补上静态类型。"""
    cache: Dict[Tuple[str, str], str] = {}
    for h in hotspots:
        key = (h.table_name, h.base_column)
        if key not in cache:
            cache[key] = _lookup_column_type(conn, h.table_name, h.base_column)
        col_type = cache[key]
        if not col_type:
            continue
        if not h.field_path or col_type.lower().startswith("json"):
            h.field_type = col_type


def _print_index_report(decisions: List[FieldDecision]) -> None:
    """输出复合类型自适应索引推荐报告。"""
    recommended = [d for d in decisions if d.decision == "create_index"]
    skipped = [d for d in decisions if d.decision == "skip" and d.net_benefit is not None]

    total_paths = len(decisions)
    total_recommended = len(recommended)

    print("\n" + "=" * 60)
    print("  复合类型自适应索引推荐报告")
    print("=" * 60)
    print(f"\n候选路径: {total_paths} | 推荐索引: {total_recommended}")
    print()

    # 推荐索引
    for i, d in enumerate(recommended, 1):
        idx_label = d.index_type.upper()
        type_str = f" ({d.field_type})" if d.field_type else ""
        if d.field_path:
            path_label = f"{d.table_name}.({d.base_column}).{d.field_path}{type_str}"
        else:
            path_label = f"{d.table_name}.{d.base_column}{type_str}"
        ddl = _generate_ddl_for_decision(d)
        d.ddl = ddl

        print(f"#{i} [{idx_label}] {path_label}")
        print(f"   频次: {d.total_calls} | 净收益: +{d.net_benefit:.0f}ms | α: {d.alpha:.2f}")
        print(f"   → {ddl}")
        print()

    # 跳过的路径
    if skipped:
        # 只显示净收益为负的跳过项
        negative = [d for d in skipped if d.net_benefit <= 0]
        if negative:
            print("跳过 (净收益为负):")
            for d in negative[:5]:
                if d.field_path:
                    label = f"({d.base_column}).{d.field_path}"
                else:
                    label = d.base_column
                print(f"   - {label} — 索引维护成本高于查询收益")
            print()


def _print_decisions(rows: List[FieldDecision], topk: int) -> None:
    """详细决策输出（调试用）。"""
    print("\n[Decisions - Detail]")
    if not rows:
        print("  (空)")
        return
    for d in rows[:topk]:
        if d.field_path:
            label = f"{d.table_name}.{d.base_column}.{d.field_path}"
        else:
            label = f"{d.table_name}.{d.base_column}"
        print(
            f"  {label:40s}  "
            f"α={d.alpha:.2f}  "
            f"saved={d.saved_cost:8.1f}ms  "
            f"maint={d.maintenance_cost:7.1f}ms  "
            f"net={d.net_benefit:+9.1f}  "
            f"idx={d.index_type:5s}  "
            f"→ {d.decision}"
        )
        print(f"      reason: {d.reason}")


def _group_accesses(
    stats: List[QueryStat],
) -> Tuple[List[FieldAccess], Dict[FieldKey, List[FieldAccess]]]:
    """从所有 SQL 抽取 FieldAccess，并按字段 key 分组。"""
    all_accesses: List[FieldAccess] = []
    grouped: Dict[FieldKey, List[FieldAccess]] = defaultdict(list)
    for s in stats:
        for acc in extract_field_accesses(s.query, s.queryid):
            all_accesses.append(acc)
            grouped[(acc.table_name, acc.base_column, acc.field_path)].append(acc)
    return all_accesses, grouped


def _collect_write_stats(
    conn, hotspots: List[HotspotField]
) -> Dict[str, WriteStats]:
    """对 hotspot 涉及的每张表拉取写统计（去重）。"""
    tables = {h.table_name for h in hotspots}
    out: Dict[str, WriteStats] = {}
    for t in tables:
        ws = fetch_write_stats(conn, t)
        if ws is not None:
            out[t] = ws
    return out


def _collect_presence(
    conn, hotspots: List[HotspotField]
) -> Dict[FieldKey, float]:
    """对每个 hotspot 字段估计出现率。"""
    out: Dict[FieldKey, float] = {}
    for h in hotspots:
        key = (h.table_name, h.base_column, h.field_path)
        if key in out:
            continue
        rate = estimate_presence_rate(
            conn, h.table_name, h.base_column, h.field_path
        )
        out[key] = rate
    return out


def run_analyze(conn, topk: int) -> None:
    """端到端分析：hotspot 识别 + Cost Model 决策 + 索引推荐。"""
    # 1. pg_stat_statements
    stats = fetch_query_stats(conn)
    stats_by_queryid = {s.queryid: s for s in stats}

    # 2. 抽取 FieldAccess
    _, accesses_by_field = _group_accesses(stats)

    # 3. Hotspot 聚合（复用已有逻辑）
    flat_accesses = [a for lst in accesses_by_field.values() for a in lst]
    groups = aggregate(flat_accesses, stats_by_queryid)
    hotspots = to_hotspot_fields(groups)
    save_hotspots(conn, hotspots)
    _print_hotspots(hotspots, topk)

    if not hotspots:
        print("\n[Cost Model] 无 hotspot，跳过决策。")
        return

    # 4. 列类型 + 写统计 + 出现率
    _fill_column_types(conn, hotspots)
    write_stats_by_table = _collect_write_stats(conn, hotspots)
    presence_by_field = _collect_presence(conn, hotspots)

    # 5. Cost Model + 索引推荐
    decisions = compute_decisions(
        hotspots=hotspots,
        accesses_by_field=accesses_by_field,
        stats_by_queryid=stats_by_queryid,
        write_stats_by_table=write_stats_by_table,
        presence_by_field=presence_by_field,
        cfg=Config.CostModel,
    )

    # 为推荐的索引生成 DDL
    for d in decisions:
        if d.decision == "create_index":
            d.ddl = _generate_ddl_for_decision(d)

    save_decisions(conn, decisions)

    # 6. 输出报告
    _print_index_report(decisions)
    _print_decisions(decisions, topk)


def cmd_demo(args: argparse.Namespace) -> None:
    """确认 materials_bench_v3 已有数据 → 跑 v3 workload → 分析并推荐索引。"""
    conn = get_conn()
    try:
        _apply_schema(conn)
        print("\n[1/4] 检查 materials_bench_v3 ...")
        ensure_bench_table(conn)
        rows = bench_row_count(conn)
        print(f"  ✓ {Config.BENCH_TABLE} 约 {rows} 行")
        if rows <= 0:
            raise SystemExit(
                "materials_bench_v3 是空表。请先按 benchmark/README.md 用 "
                "materials_bench_data_v3_gen.py --rows 10000000 --seed 0.42 生成数据。"
            )
        reset_pg_stat(conn)
        print("[2/4] 执行 materials_bench_v3 workload ...")
        run_workload(conn, repeats=args.repeats)
        print("[3/4] 分析与索引推荐...")
        run_analyze(conn, args.topk)
        print("[4/4] 完成")
    finally:
        conn.close()


def _format_mb(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "-"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _print_phase2_report(
    queries: List[WorkloadQuery],
    candidates: List[IndexCandidate],
    matrix: RelevanceMatrix,
    estimates_by_cid: Dict[str, List[BenefitEstimate]],
    calibration: Optional[CalibrationResult],
    topk: int,
) -> None:
    """输出 Phase 1 + Phase 2 统一尺度异构索引评估与校准报告。"""
    q_by_id = {q.qid: q for q in queries}
    by_am: Dict[str, int] = defaultdict(int)
    for c in candidates:
        by_am[c.access_method.upper()] += 1

    whatif_cands = [c for c in candidates if c.supported_by_what_if]
    proxy_cands = [c for c in candidates if not c.supported_by_what_if]

    print("\n" + "=" * 78)
    print("  异构索引推荐评估报告 (Phase 1+2: 分流估计 + 访问方法校正 G_t + 采样校准 δ_t)")
    print("=" * 78)
    am_summary = ", ".join(f"{am}={cnt}" for am, cnt in sorted(by_am.items()))
    print(f"查询数: {len(queries)} | 候选索引: {len(candidates)} ({am_summary})")
    print(f"通道分流: What-if={len(whatif_cands)} | Proxy={len(proxy_cands)}")
    print(
        f"语义剪枝矩阵 A(i,q): 总对数={matrix.total_pairs} | "
        f"保留={matrix.kept_pairs} | 剔除={matrix.pruned_pairs} "
        f"(剪枝率 {matrix.pruning_ratio * 100:.1f}%)"
    )

    # 1. 多保真度采样校准系数 δ_t 与物化测量摘要
    if calibration is not None:
        srows_str = ", ".join(f"{t}={n}" for t, n in calibration.sample_rows_by_table.items())
        print(f"\n[多保真度采样校准 δ_t = median(B_obs / B_hat)]  采样表: {srows_str or '-'}")
        for am in sorted(calibration.delta_by_am.keys()):
            delta = calibration.delta_by_am[am]
            cnt = calibration.sample_count_by_am.get(am, 0)
            note = f"samples={cnt}" if cnt > 0 else "无有效样本 → 兜底 δ=1.0"
            print(f"  {am.upper():8s}  δ={delta:.6f}  ({note})")

        if calibration.measurements:
            print("\n[采样表物化实测明细 (top-k / 访问方法)]")
            for cid, m in calibration.measurements.items():
                if m.error:
                    print(f"  - {cid} [{m.access_method.upper()}] 建索引失败: {m.error}")
                    continue
                q_obs_sum = sum(m.query_obs_benefits.values())
                print(
                    f"  - {cid} [{m.access_method.upper()}]  "
                    f"B_obs≈{q_obs_sum:>8.1f}ms  "
                    f"size≈{_format_mb(m.est_full_index_bytes):>9s}  "
                    f"build≈{m.est_full_build_time_ms/1000.0:>5.1f}s  "
                    f"write(ins/upd/del)={m.c_ins_ms:.3f}/{m.c_upd_ms:.3f}/{m.c_del_ms:.3f}ms/row"
                )

    # 2. 统一尺度异构候选总榜
    unit = "ms" if calibration is not None else "cost"
    rows = []
    for c in candidates:
        ests = estimates_by_cid.get(c.candidate_id, [])
        raw_sum = sum(
            e.raw_benefit * (q_by_id[e.qid].calls if e.qid in q_by_id else 1) for e in ests
        )
        corr_sum = sum(
            e.corrected_benefit * (q_by_id[e.qid].calls if e.qid in q_by_id else 1) for e in ests
        )
        cal_sum = sum(
            e.calibrated_benefit * (q_by_id[e.qid].calls if e.qid in q_by_id else 1) for e in ests
        )
        avg_rho = (
            sum(e.correction_factor for e in ests) / len(ests) if ests else 1.0
        )
        delta = ests[0].calibration_delta if ests else 1.0
        est_bytes = max((e.est_index_bytes for e in ests), default=0)
        qids = [e.qid for e in ests if e.raw_benefit > 0] or [e.qid for e in ests]
        ch = ests[0].channel if ests else ("what_if" if c.supported_by_what_if else "proxy")
        rows.append((cal_sum, corr_sum, raw_sum, avg_rho, delta, est_bytes, ch, qids, c))

    rows.sort(key=lambda x: (x[0], x[1]), reverse=True)

    print(f"\n[统一尺度异构候选排名 (Top {min(topk, len(rows))}, 校准收益单位: {unit})]")
    for rank, (cal_sum, corr_sum, raw_sum, avg_rho, delta, est_bytes, ch, qids, c) in enumerate(
        rows[:topk], 1
    ):
        tag = c.access_method.upper()
        if c.opclass:
            tag += f"/{c.opclass}"
        if c.partial_predicate:
            tag += "/PARTIAL"
        q_str = ",".join(qids) if qids else "-"
        print(
            f"  #{rank:<2d} [{tag:<22s}] ({ch:<7s})  "
            f"B_tilde={cal_sum:>9.1f}{unit}  "
            f"(B_raw={raw_sum:>10.0f}, ρ={avg_rho:.2f}, δ={delta:.5f})  "
            f"size≈{_format_mb(est_bytes):>9s}  Q={q_str}"
        )
        print(f"       DDL: {c.ddl}")


def _print_phase3_report(
    queries: List[WorkloadQuery],
    candidates: List[IndexCandidate],
    matrix: RelevanceMatrix,
    estimates_by_cid: Dict[str, List[BenefitEstimate]],
    calibration: Optional[CalibrationResult],
    costs_by_cid: Dict[str, MultiDimCost],
    selection: SelectionResult,
    write_profiles: Dict[str, WorkloadWriteProfile],
    topk: int,
    show_candidates: bool = False,
) -> None:
    """输出完整 6 步端到端异构索引推荐报告。"""
    q_by_id = {q.qid: q for q in queries}
    by_am: Dict[str, int] = defaultdict(int)
    for c in candidates:
        by_am[c.access_method.upper()] += 1

    whatif_cands = [c for c in candidates if c.supported_by_what_if]
    proxy_cands = [c for c in candidates if not c.supported_by_what_if]

    print("\n" + "=" * 78)
    print("  面向复杂数据类型的异构索引自动推荐报告 (Steps 1~6 完整闭环)")
    print("=" * 78)
    am_summary = ", ".join(f"{am}={cnt}" for am, cnt in sorted(by_am.items()))
    print(f"查询数: {len(queries)} | 候选索引: {len(candidates)} ({am_summary})")
    print(f"通道分流: What-if={len(whatif_cands)} | Proxy={len(proxy_cands)}")
    print(
        f"语义剪枝矩阵 A(i,q): 总对数={matrix.total_pairs} | "
        f"保留={matrix.kept_pairs} | 剔除={matrix.pruned_pairs} "
        f"(剪枝率 {matrix.pruning_ratio * 100:.1f}%)"
    )

    if write_profiles:
        wp_parts = [
            f"{t}(ins={w.lambda_ins:.0f}, upd={w.lambda_upd:.0f}, del={w.lambda_del:.0f})"
            for t, w in sorted(write_profiles.items())
        ]
        print(f"写负载 Profile: {', '.join(wp_parts)}")

    # 1. 多保真度采样校准摘要
    if calibration is not None:
        srows_str = ", ".join(f"{t}={n}" for t, n in calibration.sample_rows_by_table.items())
        delta_str = " | ".join(
            f"{am.upper()}:δ={calibration.delta_by_am[am]:.5f}(n={calibration.sample_count_by_am.get(am, 0)})"
            for am in sorted(calibration.delta_by_am.keys())
        )
        print(f"多保真度校准 [{srows_str or '-'}]: {delta_str}")

    # 2. 最终推荐的异构索引集合（贪心选择结果）
    score_mode = "Score_ratio=收益/(1+C_total)" if selection.strict_budget_mode else "Score=收益-C_total"
    budget_str = (
        f"存储预算≤{_format_mb(selection.storage_budget_bytes)}"
        if selection.storage_budget_bytes is not None
        else "无存储硬上限"
    )
    max_str = f", 数量≤{selection.max_indexes}" if selection.max_indexes is not None else ""
    sel_by_am: Dict[str, int] = defaultdict(int)
    for item in selection.selected:
        sel_by_am[item.candidate.access_method.upper()] += 1
    sel_am_str = ", ".join(f"{am}={cnt}" for am, cnt in sorted(sel_by_am.items())) or "无"

    print(
        f"\n[最终推荐异构索引集合: {len(selection.selected)} 个 ({sel_am_str})]  "
        f"模式: {score_mode} | 约束: {budget_str}{max_str}"
    )
    print(
        f"汇总: 预计总读收益 +{selection.total_benefit_ms:.1f}ms | "
        f"总存储 ≈{_format_mb(selection.total_storage_bytes)} | "
        f"总构建 ≈{selection.total_build_time_ms/1000.0:.1f}s | "
        f"总写维护 ≈{selection.total_maint_cost_ms:.1f}ms"
    )
    print()

    if not selection.selected:
        print("  (当前约束与代价权重下无可推荐的正收益索引)")
    else:
        for item in selection.selected:
            c = item.candidate
            cost = item.cost
            tag = c.access_method.upper()
            if c.opclass:
                tag += f"/{c.opclass}"
            if c.partial_predicate:
                tag += "/PARTIAL"
            score_label = f"ratio={item.score:.2f}" if selection.strict_budget_mode else f"score=+{item.score:.1f}"
            print(
                f"  #{item.step:<2d} [{tag:<22s}]  "
                f"边际收益=+{item.marginal_benefit_ms:>7.1f}ms  "
                f"C_total={cost.c_total:>7.1f}  ({score_label})"
            )
            print(
                f"       三维代价: 存储≈{cost.storage_mb:>6.1f}MB | "
                f"构建≈{cost.c_build:>5.1f}s | 写维护≈{cost.c_maint:>6.1f}ms"
            )
            print(f"       目标查询: {', '.join(item.target_queries)}")
            print(f"       推荐理由: {item.reason}")
            print(f"       DDL:      {c.ddl}")

    # 3. 跳过候选摘要
    if selection.skipped:
        print(f"\n[未入选候选: {len(selection.skipped)} 个 (前 {min(8, len(selection.skipped))} 条)]")
        for cand, why in selection.skipped[:8]:
            tag = cand.access_method.upper()
            if cand.opclass:
                tag += f"/{cand.opclass}"
            if cand.partial_predicate:
                tag += "/PARTIAL"
            print(f"  - [{tag:<20s}] {cand.candidate_id}: {why}")

    # 4. 可选：展示校准后的全部候选排名
    if show_candidates:
        _print_phase2_report(
            queries=queries,
            candidates=candidates,
            matrix=matrix,
            estimates_by_cid=estimates_by_cid,
            calibration=calibration,
            topk=topk,
        )


def cmd_recommend(args: argparse.Namespace) -> None:
    """专利完整 6 步端到端流程：
    1) 工作负载与统计采集 + AST 提取
    2) 11 条映射规则候选生成 + what-if 标志
    3) 四要素语义剪枝与稀疏矩阵 A(i, q)
    4) What-if / Proxy 分流收益估计
    5) 访问方法校正 G_t + 多保真度采样校准 δ_t
    6) 多维代价模型 C_total + 预算约束迭代贪心选择
    """
    conn = get_conn()
    try:
        # 1. 加载工作负载
        if args.from_pgss:
            print("[1/6] 从 pg_stat_statements 加载工作负载...")
            queries = load_workload_from_pgss(conn, table_filter=args.table)
        else:
            wl_path = Path(args.workload)
            print(f"[1/6] 从 SQL 文件加载工作负载: {wl_path}")
            queries = load_workload_from_sql_file(wl_path)

        if not queries:
            print("  ! 工作负载为空，退出。")
            return
        print(f"  ✓ 加载 {len(queries)} 条查询")

        # 2. 元数据采集 + pglast AST 谓词提取
        tables = sorted({t for q in queries for t in extract_tables_from_sql(q.sql)})
        print(f"[2/6] 采集元数据 ({', '.join(tables)}) 并执行 AST 谓词提取...")
        catalog = load_table_stats(conn, tables)
        all_preds: List[Predicate] = []
        preds_by_qid: Dict[str, List[Predicate]] = {}
        for q in queries:
            q_preds = extract_predicates(q, catalog)
            preds_by_qid[q.qid] = q_preds
            all_preds.extend(q_preds)
        print(f"  ✓ 共提取 {len(all_preds)} 条结构化谓词/排序/连接访问")

        # 3. 映射规则候选生成 + 稀疏相关性矩阵语义剪枝
        print("[3/6] 生成异构候选索引并执行四要素语义剪枝...")
        cap_matrix = {} if args.all_proxy else None
        gen = CandidateGenerator(capability_matrix=cap_matrix)
        candidates = gen.generate(all_preds, catalog)
        matrix = build_relevance_matrix(candidates, queries, preds_by_qid)
        print(
            f"  ✓ 生成 {len(candidates)} 个候选索引；"
            f"剪枝后保留 {matrix.kept_pairs}/{matrix.total_pairs} 个 (候选, 查询) 对"
        )

        # 4 & 5. 分流估计 + 校正 G_t + 多保真度采样校准 δ_t
        mode_notes = []
        if args.ignore_existing:
            mode_notes.append("隐藏现有物理索引")
        if args.all_proxy:
            mode_notes.append("全代理模式/实施例二")
        note_str = f"（{'，'.join(mode_notes)}）" if mode_notes else ""

        with SampleSandbox(
            conn,
            catalog=catalog,
            sample_percent=args.sample_pct,
        ) as sandbox:
            print(f"[4/6] 执行 What-if / Proxy 分流估计与访问方法校正 G_t{note_str}...")
            proxy_est = TypeAwareProxyEstimator(
                sandbox=sandbox,
                catalog=catalog,
                predicates_by_qid=preds_by_qid,
            )
            estimator = HypoPGWhatIfEstimator(
                conn, catalog=catalog, ignore_existing=args.ignore_existing
            )
            estimates_by_cid, _ = estimator.estimate_all(
                candidates=candidates,
                queries=queries,
                matrix=matrix,
                proxy_estimator=proxy_est,
            )
            apply_method_corrections(candidates, estimates_by_cid, catalog, preds_by_qid)

            calibration: Optional[CalibrationResult] = None
            if not args.no_calibrate:
                print(
                    f"[5/6] 多保真度采样校准 (sample={args.sample_pct}%, "
                    f"top_k={args.calib_topk}/访问方法)..."
                )
                calibrator = MultiFidelityCalibrator(conn, sandbox=sandbox, catalog=catalog)
                calibration = calibrator.calibrate(
                    candidates=candidates,
                    queries=queries,
                    estimates_by_cid=estimates_by_cid,
                    top_k=args.calib_topk,
                )
            else:
                print("[5/6] 已跳过采样校准 (--no-calibrate)")

        # 6. 多维代价模型 + 迭代贪心选择
        print("[6/6] 构建多维代价模型并执行预算约束贪心选择...")
        write_profiles = build_write_profiles(
            conn=conn,
            tables=tables,
            preset=args.write_profile,
            lambda_ins=args.lambda_ins,
            lambda_upd=args.lambda_upd,
            lambda_del=args.lambda_del,
        )
        costs_by_cid = estimate_multidim_costs(
            candidates=candidates,
            estimates_by_cid=estimates_by_cid,
            calibration=calibration,
            catalog=catalog,
            write_profiles=write_profiles,
            alpha=args.alpha,
            beta=args.beta,
            gamma=args.gamma,
        )
        selector = GreedyIndexSelector(
            whatif_estimator=None if args.all_proxy else estimator,
        )
        selection = selector.select(
            candidates=candidates,
            queries=queries,
            matrix=matrix,
            estimates_by_cid=estimates_by_cid,
            costs_by_cid=costs_by_cid,
            storage_budget_mb=args.budget_mb,
            max_indexes=args.max_indexes,
        )

        _print_phase3_report(
            queries=queries,
            candidates=candidates,
            matrix=matrix,
            estimates_by_cid=estimates_by_cid,
            calibration=calibration,
            costs_by_cid=costs_by_cid,
            selection=selection,
            write_profiles=write_profiles,
            topk=args.topk,
            show_candidates=args.show_candidates,
        )
    finally:
        conn.close()


def cmd_analyze(args: argparse.Namespace) -> None:
    """仅根据当前 pg_stat_statements 做分析。"""
    conn = get_conn()
    try:
        _apply_schema(conn)
        run_analyze(conn, args.topk)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="PostgreSQL 复合类型自适应索引推荐系统"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser(
        "demo",
        help="在已有 materials_bench_v3 上跑 v3 workload 并输出索引推荐",
    )
    p_demo.add_argument(
        "--topk",
        type=int,
        default=10,
        help="输出前 K 条 hotspot / decision（默认 10）",
    )
    p_demo.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="每条 workload 查询执行次数（默认 1）",
    )
    p_demo.set_defaults(func=cmd_demo)

    p_analyze = sub.add_parser("analyze", help="仅分析已有 pg_stat_statements")
    p_analyze.add_argument(
        "--topk",
        type=int,
        default=10,
        help="输出前 K 条 hotspot / decision（默认 10）",
    )
    p_analyze.set_defaults(func=cmd_analyze)

    default_wl = str(
        Path(__file__).resolve().parent / "benchmark" / "materials_bench_workload_selected.sql"
    )
    p_rec = sub.add_parser(
        "recommend",
        help="异构索引自动推荐 (Steps 1~6)：AST 提取 + 映射规则 + 语义剪枝 + 分流估计 + 采样校准 + 多维代价贪心选择",
    )
    p_rec.add_argument(
        "--workload",
        default=default_wl,
        help="工作负载 SQL 文件路径（默认 benchmark/materials_bench_workload_selected.sql）",
    )
    p_rec.add_argument(
        "--from-pgss",
        action="store_true",
        help="从 pg_stat_statements 读取工作负载而非 SQL 文件",
    )
    p_rec.add_argument(
        "--table",
        default=None,
        help="配合 --from-pgss 使用，只保留包含该表名的查询",
    )
    p_rec.add_argument(
        "--ignore-existing",
        action="store_true",
        help="通过 hypopg_hide_index 在当前会话隐藏表上已有物理索引（不修改库）",
    )
    p_rec.add_argument(
        "--all-proxy",
        action="store_true",
        help="全代理模式（实施例二）：不依赖 What-if，所有访问方法统一走代理估计与采样校准",
    )
    p_rec.add_argument(
        "--no-calibrate",
        action="store_true",
        help="跳过采样表真实物化校准（仅运行代理估计与访问方法校正 G_t）",
    )
    p_rec.add_argument(
        "--sample-pct",
        type=float,
        default=Config.Calibration.SAMPLE_PERCENT,
        help="临时采样表抽样百分比（默认 1.0%%）",
    )
    p_rec.add_argument(
        "--calib-topk",
        type=int,
        default=Config.Calibration.CALIBRATION_TOP_K,
        help="每种访问方法抽取物化校准的候选数量 top-k（默认 2）",
    )
    p_rec.add_argument(
        "--budget-mb",
        type=float,
        default=None,
        help="索引存储预算上限 (MB)；指定时启用严格预算比值评分 Score_ratio",
    )
    p_rec.add_argument(
        "--max-indexes",
        type=int,
        default=None,
        help="最大推荐索引数量上限",
    )
    p_rec.add_argument(
        "--write-profile",
        choices=list(Config.Selection.WRITE_PRESETS.keys()),
        default=None,
        help="写负载场景预设（read-heavy / balanced / write-heavy）；默认读取 pg_stat_user_tables",
    )
    p_rec.add_argument("--lambda-ins", type=float, default=None, help="自定义评估周期 INSERT 行数")
    p_rec.add_argument("--lambda-upd", type=float, default=None, help="自定义评估周期 UPDATE 行数")
    p_rec.add_argument("--lambda-del", type=float, default=None, help="自定义评估周期 DELETE 行数")
    p_rec.add_argument(
        "--alpha",
        type=float,
        default=Config.Selection.ALPHA_STORAGE,
        help=f"存储代价权重 α（默认 {Config.Selection.ALPHA_STORAGE}）",
    )
    p_rec.add_argument(
        "--beta",
        type=float,
        default=Config.Selection.BETA_BUILD,
        help=f"构建代价权重 β（默认 {Config.Selection.BETA_BUILD}）",
    )
    p_rec.add_argument(
        "--gamma",
        type=float,
        default=Config.Selection.GAMMA_MAINT,
        help=f"写维护代价权重 γ（默认 {Config.Selection.GAMMA_MAINT}）",
    )
    p_rec.add_argument(
        "--show-candidates",
        action="store_true",
        help="额外打印全部候选的校准收益排名表",
    )
    p_rec.add_argument(
        "--topk",
        type=int,
        default=30,
        help="配合 --show-candidates 使用，最多展示的候选数（默认 30）",
    )
    p_rec.set_defaults(func=cmd_recommend)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
