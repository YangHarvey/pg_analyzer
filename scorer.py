"""按字段路径聚合统计并计算热点得分。"""

from collections import Counter
from typing import Dict, List, Tuple

from config import Config
from models import FieldAccess, HotspotField, QueryStat


def compute_score(calls: int, mean_time: float, location: str) -> float:
    """calls × 平均耗时 × 位置权重（WHERE 更高）。"""
    weight = 1.0
    if location in ("WHERE", "ORDER"):
        weight = 1.5
    return float(calls) * float(mean_time) * weight


def _status_for(calls: int, score: float) -> str:
    """结合调用次数与得分划分 hot / candidate / cold（与文档示例一致）。"""
    if calls >= 100 or (score >= Config.HOT_THRESHOLD and calls >= Config.MIN_CALLS):
        return "hot"
    if calls >= 50:
        return "candidate"
    return "cold"


def aggregate(accesses: List[FieldAccess], stats_by_queryid: Dict[int, QueryStat]) -> Dict[Tuple[str, str, str], dict]:
    """
    按 key = (table, base_column, field_path) 聚合。
    同一 queryid 对同一路径只计一次，避免重复累加。
    同时聚合操作符（取调用次数最多的操作符）和字段类型。
    """
    # 同一条 SQL 对同一路径只计一次。SELECT 和 WHERE 同时出现时保留 WHERE，
    # 这样过滤操作符（LIKE / @>）不会被投影访问盖掉。
    loc_rank = {"WHERE": 3, "ORDER": 2, "SELECT": 1, "OTHER": 0}
    best_by_qk: Dict[Tuple, FieldAccess] = {}
    for acc in accesses:
        if acc.queryid not in stats_by_queryid:
            continue
        key = (acc.table_name, acc.base_column, acc.field_path)
        qk = (acc.queryid, key)
        prev = best_by_qk.get(qk)
        if prev is None or loc_rank.get(acc.location, 0) > loc_rank.get(prev.location, 0):
            best_by_qk[qk] = acc

    groups: Dict[Tuple[str, str, str], dict] = {}
    for (queryid, key), acc in best_by_qk.items():
        st = stats_by_queryid[queryid]
        if key not in groups:
            groups[key] = {
                "total_calls": 0,
                "total_exec_time": 0.0,
                "score": 0.0,
                "operator_counts": Counter(),
                "field_type": "",
            }
        g = groups[key]
        g["total_calls"] += st.calls
        g["total_exec_time"] += st.total_exec_time
        g["score"] += compute_score(st.calls, st.mean_exec_time, acc.location)
        # 聚合操作符（按 calls 权重累加）
        op = acc.operator or '='
        g["operator_counts"][op] += st.calls
        # 字段类型取第一个非空值
        if acc.field_type and not g["field_type"]:
            g["field_type"] = acc.field_type

    return groups


def to_hotspot_fields(groups: Dict[Tuple[str, str, str], dict]) -> List[HotspotField]:
    """聚合结果转为 HotspotField 列表。"""
    out: List[HotspotField] = []
    for (table_name, base_column, field_path), g in groups.items():
        tc = int(g["total_calls"])
        te = float(g["total_exec_time"])
        avg = te / tc if tc else 0.0
        sc = float(g["score"])
        # 取最主要的操作符
        op_counts = g.get("operator_counts", Counter())
        dominant_op = op_counts.most_common(1)[0][0] if op_counts else "="
        field_type = g.get("field_type", "")
        out.append(
            HotspotField(
                table_name=table_name,
                base_column=base_column,
                field_path=field_path,
                total_calls=tc,
                total_exec_time=te,
                avg_exec_time=avg,
                score=sc,
                status=_status_for(tc, sc),
                operator=dominant_op,
                field_type=field_type,
            )
        )
    out.sort(key=lambda h: h.score, reverse=True)
    return out
