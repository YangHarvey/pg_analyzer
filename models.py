"""领域数据模型。"""

from dataclasses import dataclass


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
