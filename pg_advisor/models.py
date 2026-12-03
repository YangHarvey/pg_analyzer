"""领域数据模型：覆盖 6 步异构索引推荐全流程。"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


# ============================================================
# 工作负载、元数据、谓词与异构候选模型
# ============================================================


@dataclass
class WorkloadQuery:
    """统一工作负载查询（来自 SQL 文件或 pg_stat_statements）。"""
    qid: str
    sql: str
    label: str = ""
    calls: int = 1
    mean_exec_time_ms: float = 0.0
    is_parameterized: bool = False


@dataclass
class ColumnStats:
    """表列（或复合类型列）的元数据与 pg_stats 统计。"""
    table_name: str
    column_name: str
    data_type: str                # format_type，如 text[] / numeric(8,2) / bench_basic_info
    base_type: str                # 归一化基类型，如 text / numeric / jsonb / numrange / timestamp
    is_array: bool = False
    is_jsonb: bool = False
    is_range: bool = False
    is_composite: bool = False
    null_frac: float = 0.0
    avg_width: int = 0
    n_distinct: float = 0.0
    correlation: Optional[float] = None
    # 复合类型递归子字段：{"chemical_formula": "text", "customer.city": "text", ...}
    subfields: Dict[str, str] = field(default_factory=dict)


@dataclass
class ExistingIndexInfo:
    """表上已存在的物理索引信息。"""
    oid: int
    index_name: str
    access_method: str
    indexdef: str


@dataclass
class TableStats:
    """表级元数据与统计信息。"""
    table_name: str
    relpages: int
    reltuples: int
    heap_bytes: int
    columns: Dict[str, ColumnStats] = field(default_factory=dict)
    existing_indexes: List[ExistingIndexInfo] = field(default_factory=list)


@dataclass
class Predicate:
    """从 AST 提取的结构化谓词 / 排序 / 连接访问。"""
    qid: str
    table_name: str
    column: str                   # 顶层列名
    field_path: str = ""          # 复合类型或 JSONB 子路径，顶层列为空
    expr_kind: str = "column"     # column / composite / jsonb_path / func
    expr_sql: str = ""            # 规范化后的表达式 SQL（用于表达式索引）
    operator: str = "="           # =, >, <, >=, <=, BETWEEN, LIKE, ILIKE, IN, @>, &&, <@, @?, ?, ?|, ?&, ANY, DESC, ASC, IS NOT NULL
    predicate_kind: str = "eq"    # eq / range / in / join / prefix_like / fuzzy_like / jsonb_contains / jsonb_exists / jsonb_path / array_contains / array_overlap / array_any / range_overlap / range_contains / func_expr / order_by / is_not_null
    data_type: str = ""           # 目标列或子字段的静态类型
    literal_value: Optional[str] = None
    sort_dir: str = ""            # ASC / DESC（仅 order_by）
    func_name: str = ""           # 函数名（仅 func_expr）
    location: str = "WHERE"       # WHERE / JOIN / ORDER


@dataclass
class IndexCandidate:
    """结构化异构候选索引（对齐专利步骤 2）。"""
    candidate_id: str
    table_name: str
    key_exprs: Tuple[str, ...]    # 索引键表达式元组，如 ("created_at",) 或 ("material_class", "tmit_k")
    columns: Tuple[str, ...]      # 涉及的顶层列名（用于统计查询与相关性判定）
    access_method: str            # btree / gin / gist / spgist / brin / hash
    opclass: str = ""             # text_pattern_ops / jsonb_path_ops / jsonb_ops / gin_trgm_ops 等
    partial_predicate: str = ""   # 可选部分索引 WHERE 子句（不含 WHERE 关键字）
    ddl: str = ""
    affected_qids: List[str] = field(default_factory=list)
    reason: str = ""
    supported_by_what_if: bool = True
    rule_name: str = ""           # 生成该候选的映射规则名
    expr_kind: str = "column"     # column / composite / jsonb_path / func / multi_column
    field_path: str = ""          # 复合/JSONB 路径（便于语义匹配）
    data_type: str = ""           # 主键列或子字段静态类型
    sort_dir: str = ""            # DESC / ""（若为降序 B-Tree 候选）


@dataclass
class BenefitEstimate:
    """单个候选索引 i 对查询 q 在已选集合 S 下的收益估计（初始 → 校正 → 校准）。"""
    candidate_id: str
    qid: str
    channel: str                  # "what_if" | "proxy_pending" | "proxy"
    baseline_cost: float          # Cost(q | S)
    with_index_cost: Optional[float]  # Cost(q | S U {i})，proxy_pending 时为 None
    raw_benefit: float            # 初始收益估计 B(i, q | S)（PG cost 单位）
    index_used: bool = False
    est_index_bytes: int = 0
    note: str = ""
    # Phase 2: 代理选择率、访问方法校正与多保真度采样校准
    selectivity: Optional[float] = None
    correction_factor: float = 1.0    # ρ_t(φ_t)
    corrected_benefit: float = 0.0    # B_hat = G_t(B, φ_t)
    calibration_delta: float = 1.0    # δ_t = median(B_obs / B_hat)
    calibrated_benefit: float = 0.0   # B_tilde = δ_t * B_hat（校准后统一尺度，ms）
    features: Dict[str, float] = field(default_factory=dict)


@dataclass
class SampleMeasurement:
    """单个候选索引在采样表上真实物化测得的高保真指标（Phase 2 校准 & Phase 3 代价输入）。"""
    candidate_id: str
    access_method: str
    table_name: str
    sample_rows: int
    full_rows: int
    scale_factor: float
    index_bytes_sample: int = 0
    est_full_index_bytes: int = 0
    build_time_ms_sample: float = 0.0
    est_full_build_time_ms: float = 0.0
    c_ins_ms: float = 0.0             # 单行 INSERT 写维护增量 (ms/row)
    c_upd_ms: float = 0.0             # 单行 UPDATE 写维护增量 (ms/row)
    c_del_ms: float = 0.0             # 单行 DELETE 写维护增量 (ms/row)
    query_obs_benefits: Dict[str, float] = field(default_factory=dict)   # qid -> B_obs (ms)
    query_ratios: Dict[str, float] = field(default_factory=dict)         # qid -> B_obs / B_hat
    recheck_ratio: float = 0.0
    measured_queries: List[str] = field(default_factory=list)
    error: str = ""


@dataclass
class CalibrationResult:
    """多保真度采样校准汇总结果（按访问方法分组的偏差系数 δ_t 与采样实测表）。"""
    delta_by_am: Dict[str, float] = field(default_factory=dict)
    sample_count_by_am: Dict[str, int] = field(default_factory=dict)
    measurements: Dict[str, SampleMeasurement] = field(default_factory=dict)
    sample_rows_by_table: Dict[str, int] = field(default_factory=dict)


# ============================================================
# Phase 3: 多维代价模型与贪心选择模型（对齐专利步骤 6）
# ============================================================


@dataclass
class WorkloadWriteProfile:
    """工作负载按操作类型拆分的写入频率（单位：评估周期内的写入行数）。"""
    table_name: str
    lambda_ins: float = 0.0
    lambda_upd: float = 0.0
    lambda_del: float = 0.0


@dataclass
class MultiDimCost:
    """候选索引 i 的多维代价：C_total = α·C_storage + β·C_build + γ·C_maint。"""
    storage_bytes: int
    storage_mb: float
    c_storage: float                  # 存储代价项（默认 MB）
    build_time_ms: float
    c_build: float                    # 构建代价项（默认秒）
    c_ins_ms: float                   # 单行 INSERT 维护开销 (ms/row)
    c_upd_ms: float                   # 单行 UPDATE 维护开销 (ms/row)
    c_del_ms: float                   # 单行 DELETE 维护开销 (ms/row)
    c_maint: float                    # λ_ins·C_ins + λ_upd·C_upd + λ_del·C_del (ms)
    c_total: float                    # α·C_storage + β·C_build + γ·C_maint


@dataclass
class SelectedIndex:
    """贪心循环选中的单个异构索引及其可解释推荐理由。"""
    step: int
    candidate: IndexCandidate
    marginal_benefit_ms: float
    cost: MultiDimCost
    score: float
    target_queries: List[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class SelectionResult:
    """贪心选择的最终异构索引集合与汇总指标。"""
    selected: List[SelectedIndex] = field(default_factory=list)
    skipped: List[Tuple[IndexCandidate, str]] = field(default_factory=list)
    total_benefit_ms: float = 0.0
    total_storage_bytes: int = 0
    total_build_time_ms: float = 0.0
    total_maint_cost_ms: float = 0.0
    storage_budget_bytes: Optional[int] = None
    max_indexes: Optional[int] = None
    strict_budget_mode: bool = False
