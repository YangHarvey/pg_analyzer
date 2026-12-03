"""PostgreSQL 异构索引自动推荐系统统一 CLI 入口。

子命令：
  python main.py recommend   运行 6 步异构索引推荐（支持导出 DDL / 自动执行 / JSON 报告）
  python main.py evaluate    一键端到端验收：无索引基线 -> 推荐并真实物化索引 -> 延迟实测与 <1s 校验
"""

import argparse
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

from pg_advisor import (
    Config,
    RecommendationBundle,
    get_conn,
    load_workload_from_pgss,
    load_workload_from_sql_file,
    recommend_indexes,
)
from pg_advisor.extractor import extract_tables_from_sql


DEFAULT_WORKLOAD_PATH = (
    Path(__file__).resolve().parent / "benchmark" / "materials_bench_workload_selected.sql"
)


# ======================== 报告格式化与导出 ========================


def _am_label(cand) -> str:
    tag = cand.access_method.upper()
    if cand.opclass:
        tag += f"/{cand.opclass}"
    elif cand.partial_predicate:
        tag += "/PARTIAL"
    return tag


def _print_recommendation_report(
    bundle: RecommendationBundle,
    show_candidates: bool = False,
    top_k: int = 30,
) -> None:
    queries = bundle.queries
    candidates = bundle.candidates
    matrix = bundle.matrix
    estimates_by_cid = bundle.estimates_by_cid
    calibration = bundle.calibration
    write_profiles = bundle.write_profiles
    selection = bundle.selection

    print("\n" + "=" * 78)
    print("  PostgreSQL 复杂数据类型异构索引自动推荐报告 (Steps 1~6)")
    print("=" * 78)

    am_counts: Dict[str, int] = defaultdict(int)
    wi_cnt = 0
    px_cnt = 0
    for c in candidates:
        am_counts[c.access_method.upper()] += 1
        if c.supported_by_what_if:
            wi_cnt += 1
        else:
            px_cnt += 1

    am_summary = ", ".join(f"{k}={v}" for k, v in sorted(am_counts.items()))
    print(f"查询数: {len(queries)} | 候选索引: {len(candidates)} ({am_summary})")
    print(f"通道分流: What-if={wi_cnt} | Proxy={px_cnt}")
    print(
        f"语义剪枝矩阵 A(i,q): 总对数={matrix.total_pairs} | "
        f"保留={matrix.kept_pairs} | 剔除={matrix.pruned_pairs} "
        f"(剪枝率 {matrix.pruning_ratio * 100:.1f}%)"
    )

    wp_parts = [
        f"{t}(ins={wp.lambda_ins:.0f}, upd={wp.lambda_upd:.0f}, del={wp.lambda_del:.0f})"
        for t, wp in sorted(write_profiles.items())
    ]
    print(f"写负载 Profile: {' | '.join(wp_parts)}")

    if calibration is not None:
        delta_parts = [
            f"{am.upper()}:δ={d:.5f}(n={calibration.sample_count_by_am.get(am, 0)})"
            for am, d in sorted(calibration.delta_by_am.items())
        ]
        sample_info = ", ".join(
            f"{t}={n}" for t, n in sorted(calibration.sample_rows_by_table.items())
        )
        print(f"多保真度校准 [{sample_info}]: {' | '.join(delta_parts)}")

    mode_str = (
        "Score_ratio=收益/(1+C_total)"
        if selection.strict_budget_mode
        else "Score=收益-C_total"
    )
    budget_parts = []
    if selection.storage_budget_bytes is not None:
        budget_parts.append(f"存储预算≤{selection.storage_budget_bytes / (1024 * 1024):.1f} MB")
    if selection.max_indexes is not None:
        budget_parts.append(f"数量≤{selection.max_indexes}")
    budget_str = ", ".join(budget_parts) if budget_parts else "无存储硬上限"

    sel_am_counts: Dict[str, int] = defaultdict(int)
    for s in selection.selected:
        sel_am_counts[s.candidate.access_method.upper()] += 1
    sel_am_str = ", ".join(f"{k}={v}" for k, v in sorted(sel_am_counts.items()))

    print(
        f"\n[最终推荐异构索引集合: {len(selection.selected)} 个"
        + (f" ({sel_am_str})" if sel_am_str else "")
        + f"]  模式: {mode_str} | 约束: {budget_str}"
    )
    print(
        f"汇总: 预计总读收益 +{selection.total_benefit_ms:.1f}ms | "
        f"总存储 ≈{selection.total_storage_bytes / (1024 * 1024):.1f} MB | "
        f"总构建 ≈{selection.total_build_time_ms / 1000.0:.1f}s | "
        f"总写维护 ≈{selection.total_maint_cost_ms:.1f}ms\n"
    )

    if not selection.selected:
        print("  （当前约束与写负载下无正收益候选索引）")
    else:
        for s in selection.selected:
            c = s.candidate
            cost = s.cost
            score_tag = (
                f"ratio={s.score:.2f}"
                if selection.strict_budget_mode
                else f"score={s.score:+.1f}"
            )
            print(
                f"  #{s.step:<2d} [{_am_label(c):<22s}]  "
                f"边际收益=+{s.marginal_benefit_ms:7.1f}ms  "
                f"C_total={cost.c_total:7.1f}  ({score_tag})"
            )
            print(
                f"       三维代价: 存储≈{cost.storage_mb:6.1f}MB | "
                f"构建≈{cost.c_build:5.1f}s | 写维护≈{cost.c_maint:6.1f}ms"
            )
            print(f"       目标查询: {', '.join(s.target_queries)}")
            print(f"       推荐理由: {s.reason}")
            print(f"       DDL:      {c.ddl}")

    if selection.skipped:
        print(f"\n[未入选候选: {len(selection.skipped)} 个 (前 8 条)]")
        for c, reason in selection.skipped[:8]:
            print(f"  - [{_am_label(c):<20s}] {c.candidate_id}: {reason}")

    if show_candidates:
        freq_by_qid = {q.qid: max(q.calls, 1) for q in queries}
        rows = []
        for c in candidates:
            ests = estimates_by_cid.get(c.candidate_id, [])
            tot_raw = sum(e.raw_benefit * freq_by_qid.get(e.qid, 1) for e in ests)
            tot_corr = sum(e.corrected_benefit * freq_by_qid.get(e.qid, 1) for e in ests)
            tot_cal = sum(e.calibrated_benefit * freq_by_qid.get(e.qid, 1) for e in ests)
            qids = [e.qid for e in ests if e.calibrated_benefit > 0]
            rows.append((tot_cal, tot_corr, tot_raw, c, qids))
        rows.sort(key=lambda x: x[0], reverse=True)
        print(f"\n[全部候选收益明细 (Top {min(top_k, len(rows))})]")
        for i, (tot_cal, tot_corr, tot_raw, c, qids) in enumerate(rows[:top_k], 1):
            print(
                f"  {i:2d}. [{_am_label(c):<20s}] cal={tot_cal:8.1f}ms "
                f"corr={tot_corr:10.1f} raw={tot_raw:10.1f} qids={','.join(qids)} "
                f"({c.candidate_id})"
            )


def _bundle_to_dict(bundle: RecommendationBundle, elapsed_s: float) -> dict:
    sel = bundle.selection
    return {
        "elapsed_s": round(elapsed_s, 3),
        "tables": bundle.tables,
        "num_queries": len(bundle.queries),
        "num_candidates": len(bundle.candidates),
        "pruning_ratio": round(bundle.matrix.pruning_ratio, 4),
        "calibration_delta": (
            {k: round(v, 6) for k, v in bundle.calibration.delta_by_am.items()}
            if bundle.calibration is not None
            else {}
        ),
        "summary": {
            "selected_count": len(sel.selected),
            "predicted_benefit_ms": round(sel.total_benefit_ms, 2),
            "predicted_storage_mb": round(sel.total_storage_bytes / (1024 * 1024), 2),
            "predicted_build_s": round(sel.total_build_time_ms / 1000.0, 2),
            "predicted_maint_ms": round(sel.total_maint_cost_ms, 2),
        },
        "selected_indexes": [
            {
                "step": s.step,
                "candidate_id": s.candidate.candidate_id,
                "table": s.candidate.table_name,
                "access_method": s.candidate.access_method,
                "opclass": s.candidate.opclass,
                "partial_predicate": s.candidate.partial_predicate,
                "ddl": s.candidate.ddl,
                "target_queries": s.target_queries,
                "marginal_benefit_ms": round(s.marginal_benefit_ms, 2),
                "storage_mb": round(s.cost.storage_mb, 2),
                "build_s": round(s.cost.c_build, 2),
                "maint_ms": round(s.cost.c_maint, 2),
                "c_total": round(s.cost.c_total, 2),
                "score": round(s.score, 4),
                "reason": s.reason,
            }
            for s in sel.selected
        ],
    }


def _write_ddl_file(path: Path, bundle: RecommendationBundle) -> None:
    lines = [
        "-- Auto-generated by pg_analyzer heterogeneous index advisor",
        f"-- Tables: {', '.join(bundle.tables)} | Indexes: {len(bundle.selection.selected)}",
        "",
    ]
    for s in bundle.selection.selected:
        lines.append(f"-- #{s.step} [{_am_label(s.candidate)}] target={','.join(s.target_queries)} est_size={s.cost.storage_mb:.1f}MB")
        lines.append(s.candidate.ddl)
    lines.append("")
    for t in bundle.tables:
        lines.append(f"ANALYZE {t};")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ======================== 子命令: recommend ========================


def _load_queries(conn, args: argparse.Namespace):
    if args.from_pgss:
        print("[1/6] 从 pg_stat_statements 加载工作负载...")
        queries = load_workload_from_pgss(conn, table_filter=args.table)
    else:
        wl_path = Path(args.workload)
        print(f"[1/6] 从 SQL 文件加载工作负载: {wl_path}")
        queries = load_workload_from_sql_file(wl_path)
    return queries


def cmd_recommend(args: argparse.Namespace) -> None:
    conn = get_conn(args.dsn)
    try:
        t0 = time.perf_counter()
        queries = _load_queries(conn, args)
        if not queries:
            print("  ! 工作负载为空，退出。")
            return
        print(f"  ✓ 加载 {len(queries)} 条查询")

        bundle = recommend_indexes(
            conn,
            queries,
            ignore_existing=args.ignore_existing,
            all_proxy=args.all_proxy,
            enable_calibration=not args.no_calibrate,
            sample_percent=args.sample_pct,
            calib_top_k=args.calib_topk,
            storage_budget_mb=args.budget_mb,
            max_indexes=args.max_indexes,
            write_profile=args.write_profile,
            lambda_ins=args.lambda_ins,
            lambda_upd=args.lambda_upd,
            lambda_del=args.lambda_del,
            alpha=args.alpha,
            beta=args.beta,
            gamma=args.gamma,
            verbose=True,
        )
        elapsed_s = time.perf_counter() - t0
        _print_recommendation_report(
            bundle,
            show_candidates=args.show_candidates,
            top_k=args.topk,
        )
        print(f"\n推荐总耗时: {elapsed_s:.2f}s")

        if args.output_ddl:
            out_path = Path(args.output_ddl)
            _write_ddl_file(out_path, bundle)
            print(f"已导出推荐 DDL 至: {out_path}")

        if args.apply and bundle.selection.selected:
            print(f"\n正在目标库真实创建 {len(bundle.selection.selected)} 个推荐索引...")
            conn.rollback()
            conn.autocommit = True
            with conn.cursor() as cur:
                for s in bundle.selection.selected:
                    tb0 = time.perf_counter()
                    cur.execute(s.candidate.ddl)
                    print(f"  ✓ {s.candidate.candidate_id} ({time.perf_counter() - tb0:.2f}s)")
                for t in bundle.tables:
                    cur.execute(f"ANALYZE {t}")
            print("  ✓ 全部索引创建并 ANALYZE 完成。")

        if args.json_out:
            jp = Path(args.json_out)
            jp.parent.mkdir(parents=True, exist_ok=True)
            jp.write_text(
                json.dumps(_bundle_to_dict(bundle, elapsed_s), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"已导出 JSON 报告至: {jp}")
    finally:
        conn.close()


# ======================== 子命令: evaluate (评测中心一键验收) ========================


def _collect_scan_nodes(plan: dict, out: List[str]) -> None:
    nt = plan.get("Node Type", "")
    if "Scan" in nt:
        idx = plan.get("Index Name")
        out.append(f"{nt}({idx})" if idx else nt)
    for ch in plan.get("Plans", []) or []:
        _collect_scan_nodes(ch, out)


def _benchmark_queries(cur, queries, repeats: int = 3) -> Dict[str, dict]:
    results: Dict[str, dict] = {}
    for q in queries:
        cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + q.sql)
        cur.fetchone()
        runs: List[float] = []
        scans: List[str] = []
        actual_rows = 0
        for _ in range(repeats):
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + q.sql)
            pj = cur.fetchone()[0][0]
            runs.append(float(pj["Execution Time"]))
            actual_rows = int(pj["Plan"].get("Actual Rows", 0))
            if not scans:
                _collect_scan_nodes(pj["Plan"], scans)
        results[q.qid] = {
            "median_ms": statistics.median(runs),
            "runs_ms": runs,
            "rows": actual_rows,
            "scans": ", ".join(dict.fromkeys(scans)),
        }
    return results


def cmd_evaluate(args: argparse.Namespace) -> None:
    """端到端实测验收：基线延迟 -> 自动推荐 -> 真实建索引 -> 建后延迟 & 阈值校验。"""
    wl_path = Path(args.workload)
    queries = load_workload_from_sql_file(wl_path)
    if not queries:
        print("! 工作负载为空，退出。")
        sys.exit(1)

    tables = sorted({t for q in queries for t in extract_tables_from_sql(q.sql)})
    conn_eval = get_conn(args.dsn)
    conn_eval.autocommit = True
    cur = conn_eval.cursor()

    try:
        if args.drop_existing:
            print(f"[0/4] 清理目标表已有非主键索引 ({', '.join(tables)})...")
            for t in tables:
                cur.execute(
                    """
                    SELECT i.relname
                    FROM pg_index ix
                    JOIN pg_class t ON t.oid = ix.indrelid
                    JOIN pg_class i ON i.oid = ix.indexrelid
                    WHERE t.relname = %s AND NOT ix.indisprimary
                    """,
                    (t,),
                )
                for (idx_name,) in cur.fetchall():
                    cur.execute(f"DROP INDEX IF EXISTS {idx_name}")

        print(f"[1/4] 测量建索引前基线 ({len(queries)} 条查询, 1 次预热 + {args.repeats} 次取中位数)...")
        t_b0 = time.perf_counter()
        base_res = _benchmark_queries(cur, queries, repeats=args.repeats)
        base_total = sum(r["median_ms"] for r in base_res.values())
        print(f"  ✓ 基线完成 ({time.perf_counter() - t_b0:.1f}s) | 总中位延迟 = {base_total:.1f} ms")

        print(f"[2/4] 运行 6 步异构索引推荐 (sample={args.sample_pct}%, write={args.write_profile})...")
        t_r0 = time.perf_counter()
        conn_rec = get_conn(args.dsn)
        try:
            bundle = recommend_indexes(
                conn_rec,
                queries,
                ignore_existing=False,
                all_proxy=args.all_proxy,
                enable_calibration=not args.no_calibrate,
                sample_percent=args.sample_pct,
                calib_top_k=args.calib_topk,
                storage_budget_mb=args.budget_mb,
                max_indexes=args.max_indexes,
                write_profile=args.write_profile,
                alpha=args.alpha,
                beta=args.beta,
                gamma=args.gamma,
                verbose=False,
            )
        finally:
            conn_rec.close()
        rec_elapsed = time.perf_counter() - t_r0
        sel = bundle.selection
        print(
            f"  ✓ 推荐完成 ({rec_elapsed:.2f}s) | 选中 {len(sel.selected)} 个异构索引 | "
            f"预测体量 {sel.total_storage_bytes / (1024 * 1024):.1f} MB"
        )

        print(f"[3/4] 真实物化 {len(sel.selected)} 个推荐索引并执行 ANALYZE...")
        idx_build_details = []
        total_build_s = 0.0
        total_actual_bytes = 0
        for s in sel.selected:
            c = s.candidate
            tb0 = time.perf_counter()
            cur.execute(c.ddl)
            dt = time.perf_counter() - tb0
            total_build_s += dt
            cur.execute("SELECT pg_relation_size(%s)", (c.candidate_id,))
            sz = int(cur.fetchone()[0])
            total_actual_bytes += sz
            idx_build_details.append({
                "index_name": c.candidate_id,
                "access_method": _am_label(c),
                "actual_size_mb": round(sz / (1024 * 1024), 2),
                "actual_build_s": round(dt, 2),
                "ddl": c.ddl,
            })
        for t in tables:
            cur.execute(f"ANALYZE {t}")
        actual_total_mb = total_actual_bytes / (1024 * 1024)
        print(f"  ✓ 物化完成 | 实际总构建 {total_build_s:.1f}s | 实际总存储 {actual_total_mb:.1f} MB")

        print(f"[4/4] 测量建索引后真实执行延迟 ({len(queries)} 条查询, 阈值 < {args.threshold_ms:.0f} ms)...")
        opt_res = _benchmark_queries(cur, queries, repeats=args.repeats)
        opt_total = sum(r["median_ms"] for r in opt_res.values())

        print("\n" + "=" * 96)
        print(f"  端到端验收对比报告 (阈值: 单查询中位延迟 < {args.threshold_ms:.0f} ms)")
        print("=" * 96)
        print(
            f"{'QID':<5s} | {'基线(ms)':>9s} | {'优化后(ms)':>10s} | "
            f"{'加速比':>9s} | {'达标':<4s} | {'实际执行扫描路径'}"
        )
        print("-" * 96)

        passed_cnt = 0
        hit_cnt = 0
        max_opt_ms = 0.0
        query_rows = []
        for q in queries:
            b_ms = base_res[q.qid]["median_ms"]
            o_ms = opt_res[q.qid]["median_ms"]
            max_opt_ms = max(max_opt_ms, o_ms)
            sp = b_ms / max(o_ms, 0.001)
            ok = o_ms < args.threshold_ms
            if ok:
                passed_cnt += 1
            scans = opt_res[q.qid]["scans"]
            if "Index" in scans:
                hit_cnt += 1
            print(
                f"{q.qid:<5s} | {b_ms:9.2f} | {o_ms:10.2f} | "
                f"{sp:8.1f}x | {'PASS' if ok else 'FAIL':<4s} | {scans}"
            )
            query_rows.append({
                "qid": q.qid,
                "baseline_ms": round(b_ms, 3),
                "optimized_ms": round(o_ms, 3),
                "speedup": round(sp, 2),
                "passed": ok,
                "rows": opt_res[q.qid]["rows"],
                "scans": scans,
            })

        all_passed = passed_cnt == len(queries)
        print("-" * 96)
        print(
            f"总中位延迟: {base_total:.1f} ms -> {opt_total:.1f} ms "
            f"(总体加速 {base_total / max(opt_total, 0.01):.2f}x) | "
            f"最大单查询延迟: {max_opt_ms:.2f} ms"
        )
        print(
            f"索引命中率: {hit_cnt}/{len(queries)} | "
            f"推荐耗时: {rec_elapsed:.2f}s | 构建耗时: {total_build_s:.1f}s | "
            f"索引总空间: {actual_total_mb:.1f} MB"
        )
        print(
            f"验收结论: {'PASS' if all_passed else 'FAIL'} "
            f"({passed_cnt}/{len(queries)} 条查询中位延迟 < {args.threshold_ms:.0f} ms)"
        )

        if args.json_out:
            report = {
                "passed": all_passed,
                "threshold_ms": args.threshold_ms,
                "passed_queries": passed_cnt,
                "total_queries": len(queries),
                "baseline_total_ms": round(base_total, 2),
                "optimized_total_ms": round(opt_total, 2),
                "overall_speedup": round(base_total / max(opt_total, 0.01), 2),
                "max_query_ms": round(max_opt_ms, 2),
                "index_hit_queries": hit_cnt,
                "recommend_elapsed_s": round(rec_elapsed, 2),
                "actual_build_s": round(total_build_s, 2),
                "actual_storage_mb": round(actual_total_mb, 2),
                "indexes": idx_build_details,
                "queries": query_rows,
            }
            jp = Path(args.json_out)
            jp.parent.mkdir(parents=True, exist_ok=True)
            jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"已导出验收 JSON 报告至: {jp}")

        if not all_passed:
            sys.exit(1)
    finally:
        conn_eval.close()


# ======================== CLI 参数注册 ========================


def _add_common_recommend_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dsn",
        type=str,
        default=None,
        help="PostgreSQL 连接串（优先覆盖环境变量 PG_DSN 与默认配置）",
    )
    parser.add_argument(
        "--workload",
        type=str,
        default=str(DEFAULT_WORKLOAD_PATH),
        help="工作负载 SQL 文件路径（默认 benchmark/materials_bench_workload_selected.sql）",
    )
    parser.add_argument(
        "--all-proxy",
        action="store_true",
        help="全代理模式：不依赖 HypoPG，所有访问方法统一走代理估计与采样校准",
    )
    parser.add_argument(
        "--no-calibrate",
        action="store_true",
        help="跳过采样表真实物化校准（仅运行代理估计与访问方法校正 G_t）",
    )
    parser.add_argument(
        "--sample-pct",
        type=float,
        default=Config.Calibration.SAMPLE_PERCENT,
        help="临时采样表抽样百分比（默认 1.0%%；百万表建议 5.0%%）",
    )
    parser.add_argument(
        "--calib-topk",
        type=int,
        default=Config.Calibration.CALIBRATION_TOP_K,
        help="每种访问方法抽取物化校准的代表候选数 top-k（默认 2）",
    )
    parser.add_argument(
        "--budget-mb",
        type=float,
        default=None,
        help="索引存储预算上限 (MB)；指定时启用性价比评分 Score_ratio",
    )
    parser.add_argument(
        "--max-indexes",
        type=int,
        default=None,
        help="最大推荐索引数量上限",
    )
    parser.add_argument(
        "--write-profile",
        type=str,
        choices=["read-heavy", "balanced", "write-heavy"],
        default=None,
        help="写负载场景预设（read-heavy / balanced / write-heavy）；省略时读取 pg_stat_user_tables",
    )
    parser.add_argument("--alpha", type=float, default=Config.Selection.ALPHA_STORAGE, help="存储代价权重 α")
    parser.add_argument("--beta", type=float, default=Config.Selection.BETA_BUILD, help="构建代价权重 β")
    parser.add_argument("--gamma", type=float, default=Config.Selection.GAMMA_MAINT, help="写维护代价权重 γ")
    parser.add_argument("--json-out", type=str, default=None, help="导出结构化 JSON 报告路径")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="PostgreSQL 复杂数据类型异构索引自动推荐系统"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("recommend", help="运行 6 步异构索引推荐闭环")
    _add_common_recommend_args(p_rec)
    p_rec.add_argument("--from-pgss", action="store_true", help="从 pg_stat_statements 读取工作负载")
    p_rec.add_argument("--table", type=str, default=None, help="配合 --from-pgss 使用，按表名过滤")
    p_rec.add_argument(
        "--ignore-existing",
        action="store_true",
        help="通过 hypopg_hide_index 在当前会话隐藏已有物理索引（不修改库）",
    )
    p_rec.add_argument("--lambda-ins", type=float, default=None, help="自定义评估周期 INSERT 行数")
    p_rec.add_argument("--lambda-upd", type=float, default=None, help="自定义评估周期 UPDATE 行数")
    p_rec.add_argument("--lambda-del", type=float, default=None, help="自定义评估周期 DELETE 行数")
    p_rec.add_argument("--output-ddl", type=str, default=None, help="将推荐出的 CREATE INDEX DDL 写入 SQL 文件")
    p_rec.add_argument("--apply", action="store_true", help="在目标库直接执行推荐出的 CREATE INDEX 并 ANALYZE")
    p_rec.add_argument("--show-candidates", action="store_true", help="额外打印全部候选收益排名明细")
    p_rec.add_argument("--topk", type=int, default=30, help="配合 --show-candidates 最多展示候选数")
    p_rec.set_defaults(func=cmd_recommend)

    p_eval = sub.add_parser("evaluate", help="端到端实测验收（基线 -> 推荐并建索引 -> 延迟实测与阈值校验）")
    _add_common_recommend_args(p_eval)
    p_eval.add_argument("--repeats", type=int, default=3, help="每条查询正式测量次数，取中位数（默认 3）")
    p_eval.add_argument("--threshold-ms", type=float, default=1000.0, help="单查询中位延迟验收阈值 ms（默认 1000.0）")
    p_eval.add_argument(
        "--drop-existing",
        action="store_true",
        help="评测前先清理目标表上的已有非主键索引，以测量纯无索引基线",
    )
    p_eval.set_defaults(func=cmd_evaluate)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
