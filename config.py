"""全局配置：数据库连接、热点阈值、Cost Model 参数。"""


class CostModelConfig:
    """Cost Model 相关的可调参数。全部支持敏感性分析。"""

    # ---- α：加速比的倒数（优化后耗时占原耗时的比例）----
    # 分两个维度：location（WHERE / SELECT）× 是否 containment 查询
    ALPHA_WHERE_CONTAINMENT = 0.10  # @> 类查询，索引加速最大
    ALPHA_WHERE_DEFAULT = 0.20      # 普通 WHERE 过滤
    ALPHA_SELECT_DEFAULT = 0.40     # SELECT 列表里的投影

    # ---- 维护成本权重 ----
    # C_WRITE：单位写入事件带来的索引维护耗时（ms 等价量）
    # 实际计算中会乘以 W_AMP[index_type] 索引类型写放大系数
    C_WRITE = 0.1
    # C_STORAGE_PER_ROW：每行维护一个索引条目的固定开销（ms 等价量）
    C_STORAGE_PER_ROW = 0.001

    # ---- 决策阈值 ----
    NET_BENEFIT_THRESHOLD = 1000.0   # create_index 的净收益门槛（ms）
    WATCH_MIN_CALLS = 5               # 最低调用次数（过滤噪声字段）

    # ---- 出现率估计策略 ----
    SMALL_TABLE_THRESHOLD = 10000     # 小于此行数则全表统计，否则采样
    PRESENCE_SAMPLE_PERCENT = 1.0     # 采样百分比（TABLESAMPLE SYSTEM）


class CandidateGenConfig:
    """候选生成与 What-if 能力矩阵配置（Phase 1）。"""

    # What-if 能力矩阵（默认对齐 HypoPG 1.4.2；可配置为全 False 适配实施例二）
    WHATIF_CAPABILITY_MATRIX = {
        "btree": True,
        "hash": True,
        "brin": True,
        "bloom": True,
        "gin": False,
        "gist": False,
        "spgist": False,
    }

    # BRIN 触发门槛：大表 + 列与物理存储高度相关
    BRIN_MIN_RELPAGES = 1000
    BRIN_MIN_CORRELATION = 0.7

    # 稀疏列部分索引触发门槛（null_frac >= 0.5 时附加 WHERE col IS NOT NULL 候选）
    PARTIAL_MIN_NULL_FRAC = 0.5

    # 是否为同查询中的多标量条件生成双列复合 B-Tree 候选
    ENABLE_MULTI_COLUMN_BTREE = True
    MAX_MULTI_COLUMN_WIDTH = 2


class CalibrationConfig:
    """Phase 2 代理估计、访问方法校正与多保真度采样校准参数。"""

    # 采样表比例（TABLESAMPLE SYSTEM）与可复现种子
    SAMPLE_PERCENT = 1.0
    SAMPLE_SEED = 42

    # 每种访问方法选取评分靠前的 top-k 个候选在采样表上真实物化校准
    CALIBRATION_TOP_K = 2
    # 采样表上每条查询重复 EXPLAIN ANALYZE 次数（取中位数）
    CALIBRATION_REPEATS = 2

    # 写开销采样测量（用于 Phase 3 多维代价模型 C_ins / C_upd / C_del）
    ENABLE_WRITE_MEASUREMENT = True
    WRITE_BENCH_ROWS = 100

    # PostgreSQL 缺省页代价参考（使代理估计与优化器代价同量纲）
    SEQ_PAGE_COST = 1.0
    RANDOM_PAGE_COST = 4.0
    CPU_TUPLE_COST = 0.01
    CPU_INDEX_TUPLE_COST = 0.005


class SelectionConfig:
    """Phase 3 多维代价模型权重与贪心选择约束参数（对齐专利步骤 6）。"""

    # C_total(i, W) = α·C_storage(i) + β·C_build(i) + γ·C_maint(i, W)
    # 单位统一到 ms 等价量：C_storage 以 MB 计，C_build 以秒计，C_maint 以 ms 计
    ALPHA_STORAGE = 1.0
    BETA_BUILD = 5.0
    GAMMA_MAINT = 1.0

    # 从 pg_stat_user_tables 写速率折算写入行数时的默认评估窗口（秒）
    DEFAULT_EVAL_WINDOW_SEC = 3600.0

    # 最低正边际读收益门槛（ms），过滤极微弱噪声
    MIN_MARGINAL_BENEFIT_MS = 5.0

    # 预设写负载场景（评估周期内的 ins / upd / del 行数，用于写敏感度实验）
    WRITE_PRESETS = {
        "read-heavy": (1_000.0, 500.0, 200.0),
        "balanced": (50_000.0, 50_000.0, 10_000.0),
        "write-heavy": (500_000.0, 500_000.0, 100_000.0),
    }

    # 无采样测量时的兜底构建速度（ms / MB）与基准单行写维护代价（ms / row）
    FALLBACK_BUILD_MS_PER_MB = {
        "brin": 5.0,
        "btree": 25.0,
        "hash": 20.0,
        "spgist": 40.0,
        "gist": 60.0,
        "gin": 70.0,
    }
    FALLBACK_BASE_WRITE_MS_PER_ROW = 0.001


class Config:
    # materials_bench_v3：10,000,000 行，seed=0.42。库内已有该表时 demo 直接跑 workload。
    PG_DSN = "dbname=materials_bench user=postgres password=yangshiming host=localhost port=5432"
    DEMO_ROW_COUNT = 10000
    BENCH_TABLE = "materials_bench_v3"
    POLL_INTERVAL = 60
    HOT_THRESHOLD = 1000
    MIN_CALLS = 10

    # Cost Model 配置聚合点
    CostModel = CostModelConfig
    CandidateGen = CandidateGenConfig
    Calibration = CalibrationConfig
    Selection = SelectionConfig
