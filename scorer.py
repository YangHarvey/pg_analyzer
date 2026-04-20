"""按字段路径聚合统计并计算热点得分。"""

from typing import Dict, List, Tuple

from config import Config
from models import FieldAccess, HotspotField, QueryStat


def compute_score(calls: int, mean_time: float, location: str) -> float:
    """calls × 平均耗时 × 位置权重（WHERE 更高）。"""
    weight = 1.0
    if location == "WHERE":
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
    """
    # 先按 (queryid, key) 去重，只保留每条 SQL 对某路径的一条访问
    seen_qk = set()
    groups: Dict[Tuple[str, str, str], dict] = {}
    for acc in accesses:
        st = stats_by_queryid.get(acc.queryid)
        if st is None:
            continue
        key = (acc.table_name, acc.base_column, acc.field_path)
        qk = (acc.queryid, key)
        if qk in seen_qk:
            continue
        seen_qk.add(qk)
        if key not in groups:
            groups[key] = {
                "total_calls": 0,
                "total_exec_time": 0.0,
                "score": 0.0,
            }
        g = groups[key]
        g["total_calls"] += st.calls
        g["total_exec_time"] += st.total_exec_time
        g["score"] += compute_score(st.calls, st.mean_exec_time, acc.location)

    return groups


def to_hotspot_fields(groups: Dict[Tuple[str, str, str], dict]) -> List[HotspotField]:
    """聚合结果转为 HotspotField 列表。"""
    out: List[HotspotField] = []
    for (table_name, base_column, field_path), g in groups.items():
        tc = int(g["total_calls"])
        te = float(g["total_exec_time"])
        avg = te / tc if tc else 0.0
        sc = float(g["score"])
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
            )
        )
    out.sort(key=lambda h: h.score, reverse=True)
    return out
