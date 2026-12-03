"""Cost Model：评估字段是否值得创建索引。

模型构成：
  Benefit = calls × mean_exec_time × (1 - α)
  Cost    = C_WRITE × field_write_rate × calls × W_AMP[index_type] + C_STORAGE_PER_ROW × row_count
  NetBenefit = Benefit - Cost

α 估计：
  - containment（@>）查询：ALPHA_WHERE_CONTAINMENT
  - WHERE 普通过滤：ALPHA_WHERE_DEFAULT
  - SELECT 投影：ALPHA_SELECT_DEFAULT
  - 同一字段多条 SQL 出现时，按 calls 加权平均

决策：
  - calls < MIN_CALLS                          → skip（样本不足）
  - net_benefit ≤ 0                            → skip（无收益）
  - net_benefit < NET_BENEFIT_THRESHOLD        → skip（收益未达门槛）
  - else                                       → create_index
"""

from typing import Dict, Iterable, List, Tuple

from config import CostModelConfig
from index_advisor import get_write_amplification, recommend_index
from models import FieldAccess, FieldDecision, HotspotField, QueryStat, WriteStats


# ---- α 估计 ----

def alpha_for_access(access: FieldAccess, cfg: CostModelConfig) -> float:
    """单次访问记录对应的 α。"""
    if access.has_containment:
        return cfg.ALPHA_WHERE_CONTAINMENT
    if access.location in ("WHERE", "ORDER"):
        return cfg.ALPHA_WHERE_DEFAULT
    return cfg.ALPHA_SELECT_DEFAULT


_LOC_RANK = {"WHERE": 3, "ORDER": 2, "SELECT": 1, "OTHER": 0}


def _best_access_per_query(accesses: Iterable[FieldAccess]) -> List[FieldAccess]:
    """同一 queryid 只留一条。过滤位置优先于投影，避免 SELECT 列表盖掉 WHERE。"""
    best: Dict[int, FieldAccess] = {}
    for acc in accesses:
        prev = best.get(acc.queryid)
        if prev is None or _LOC_RANK.get(acc.location, 0) > _LOC_RANK.get(prev.location, 0):
            best[acc.queryid] = acc
    return list(best.values())


def weighted_alpha_for_field(
    accesses: Iterable[FieldAccess],
    stats_by_queryid: Dict[int, QueryStat],
    cfg: CostModelConfig,
) -> float:
    """对同一字段所有访问记录，按 calls 加权平均 α。

    权重取自 pg_stat_statements 中该 queryid 的 calls，语义更贴近真实执行次数。
    同一 queryid 只计一次；WHERE 优先于 SELECT。
    """
    num = 0.0
    den = 0.0
    for acc in _best_access_per_query(accesses):
        st = stats_by_queryid.get(acc.queryid)
        if st is None or st.calls <= 0:
            continue
        a = alpha_for_access(acc, cfg)
        num += a * st.calls
        den += st.calls
    if den <= 0:
        # 兜底：没有统计信息时，用保守的 SELECT 默认值
        return cfg.ALPHA_SELECT_DEFAULT
    return num / den


# ---- 主要操作符聚合 ----

def _dominant_operator(accesses: Iterable[FieldAccess], stats_by_queryid: Dict[int, QueryStat]) -> str:
    """聚合同一字段所有访问记录，选出调用次数最高的操作符。"""
    op_calls: Dict[str, int] = {}
    for acc in _best_access_per_query(accesses):
        st = stats_by_queryid.get(acc.queryid)
        calls = st.calls if st and st.calls > 0 else 1
        op = acc.operator or '='
        op_calls[op] = op_calls.get(op, 0) + calls
    if not op_calls:
        return '='
    return max(op_calls, key=op_calls.get)


# ---- 决策 ----

def _decide(
    total_calls: int,
    net_benefit: float,
    saved_cost: float,
    maintenance_cost: float,
    cfg: CostModelConfig,
) -> Tuple[str, str]:
    """返回 (decision, reason)。"""
    if total_calls < cfg.WATCH_MIN_CALLS:
        return (
            "skip",
            f"calls={total_calls} < min_calls={cfg.WATCH_MIN_CALLS} (样本不足)",
        )
    if net_benefit <= 0:
        return (
            "skip",
            (
                f"net_benefit={net_benefit:.1f}ms ≤ 0 "
                f"(saved={saved_cost:.1f}ms, maint={maintenance_cost:.1f}ms) — 索引维护成本高于查询收益"
            ),
        )
    if net_benefit < cfg.NET_BENEFIT_THRESHOLD:
        return (
            "skip",
            (
                f"net_benefit={net_benefit:.1f}ms < threshold={cfg.NET_BENEFIT_THRESHOLD}ms "
                f"(收益未达门槛)"
            ),
        )
    return (
        "create_index",
        (
            f"net_benefit={net_benefit:.1f}ms ≥ threshold={cfg.NET_BENEFIT_THRESHOLD}ms, "
            f"calls={total_calls} (推荐创建索引)"
        ),
    )


def compute_field_decision(
    hotspot: HotspotField,
    write_stats: WriteStats,
    presence_rate: float,
    weighted_alpha: float,
    index_type: str,
    operator: str,
    field_type: str,
    cfg: CostModelConfig,
) -> FieldDecision:
    """对单个 hotspot 字段计算决策。纯函数，便于单元测试。"""
    # Benefit
    saved_per_call = hotspot.avg_exec_time * (1.0 - weighted_alpha)
    saved_cost = hotspot.total_calls * saved_per_call

    # Cost — 增加索引类型的写放大系数
    w_amp = get_write_amplification(index_type)
    field_write_rate = write_stats.table_write_rate * presence_rate
    maintenance_cost = (
        cfg.C_WRITE * field_write_rate * hotspot.total_calls * w_amp
        + cfg.C_STORAGE_PER_ROW * write_stats.row_count
    )

    net_benefit = saved_cost - maintenance_cost

    decision, reason = _decide(
        hotspot.total_calls, net_benefit, saved_cost, maintenance_cost, cfg
    )

    return FieldDecision(
        table_name=hotspot.table_name,
        base_column=hotspot.base_column,
        field_path=hotspot.field_path,
        total_calls=hotspot.total_calls,
        avg_exec_time_ms=hotspot.avg_exec_time,
        write_rate=field_write_rate,
        presence_rate=presence_rate,
        row_count=write_stats.row_count,
        alpha=weighted_alpha,
        saved_cost=saved_cost,
        maintenance_cost=maintenance_cost,
        net_benefit=net_benefit,
        decision=decision,
        reason=reason,
        index_type=index_type,
        operator=operator,
        field_type=field_type,
    )


# ---- 批量入口 ----

def compute_decisions(
    hotspots: List[HotspotField],
    accesses_by_field: Dict[Tuple[str, str, str], List[FieldAccess]],
    stats_by_queryid: Dict[int, QueryStat],
    write_stats_by_table: Dict[str, WriteStats],
    presence_by_field: Dict[Tuple[str, str, str], float],
    cfg: CostModelConfig,
) -> List[FieldDecision]:
    """
    对所有 hotspot 字段批量计算决策。

    accesses_by_field / presence_by_field 的 key 形如 (table, base_column, field_path)。
    外层（main）负责构建这几个字典，Cost Model 只做计算。
    """
    out: List[FieldDecision] = []
    for h in hotspots:
        key = (h.table_name, h.base_column, h.field_path)
        accs = accesses_by_field.get(key, [])
        ws = write_stats_by_table.get(h.table_name)
        if ws is None:
            # 表没有写统计，跳过（也可以视为 write_rate=0）
            ws = WriteStats(
                table_name=h.table_name,
                n_tup_ins=0, n_tup_upd=0, n_tup_del=0,
                row_count=0, elapsed_seconds=0.0, table_write_rate=0.0,
            )
        presence = presence_by_field.get(key, 0.0)
        alpha = weighted_alpha_for_field(accs, stats_by_queryid, cfg)

        # 聚合操作符和字段类型
        operator = _dominant_operator(accs, stats_by_queryid)
        field_type = h.field_type if h.field_type else ""

        # 推荐索引类型
        index_type = recommend_index(field_type, operator)

        out.append(
            compute_field_decision(
                h, ws, presence, alpha,
                index_type=index_type,
                operator=operator,
                field_type=field_type,
                cfg=cfg,
            )
        )

    # 按 net_benefit 降序，便于演示
    out.sort(key=lambda d: d.net_benefit, reverse=True)
    return out
