"""领域数据模型。"""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class QueryStat:
    queryid: int
    query: str
    calls: int
    total_exec_time: float
    mean_exec_time: float
    rows: int


@dataclass
class FieldAccess:
    queryid: int
    table_name: str
    base_column: str
    field_path: str
    location: str
    # 是否为 containment 查询（如 info @> '{...}'），影响 α 估计
    has_containment: bool = False


@dataclass
class HotspotField:
    table_name: str
    base_column: str
    field_path: str
    total_calls: int
    total_exec_time: float
    avg_exec_time: float
    score: float
    status: str


@dataclass
class WriteStats:
    """表级写入统计（来自 pg_stat_user_tables）。"""
    table_name: str
    n_tup_ins: int
    n_tup_upd: int
    n_tup_del: int
    row_count: int                # 近似行数（n_live_tup）
    elapsed_seconds: float        # 自 stats_reset 起的秒数
    table_write_rate: float       # (ins + upd + del) / elapsed_seconds，单位：次/秒


@dataclass
class FieldDecision:
    """Cost Model 对单个字段的决策结果。"""
    # 标识
    table_name: str
    base_column: str
    field_path: str

    # 输入量
    total_calls: int
    avg_exec_time_ms: float
    write_rate: float             # 字段级写频率 = table_write_rate × presence_rate
    presence_rate: float          # 字段在 JSONB 中出现的比率
    row_count: int                # 表的近似行数

    # 模型中间值
    alpha: float                  # 加速比倒数（按 calls 加权平均）
    saved_cost: float             # 预计节省总耗时 (ms)
    maintenance_cost: float       # 预计维护成本 (ms 等价量)
    net_benefit: float            # saved_cost - maintenance_cost

    # 输出
    decision: str                 # "materialize" / "watch" / "skip"
    reason: str                   # 人类可读的判定理由
