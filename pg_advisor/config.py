"""全局配置：数据库连接与 6 步异构索引推荐参数。"""

import os
from typing import Optional


class CandidateGenConfig:
    """候选生成与 What-if 能力矩阵配置。"""

    # What-if 能力矩阵（默认对齐 HypoPG 1.4.2；设为空 dict 可启用全代理模式）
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
    """代理估计、访问方法校正与多保真度采样校准参数。"""

    # 采样表比例（TABLESAMPLE SYSTEM）与可复现种子
    SAMPLE_PERCENT = 1.0
    SAMPLE_SEED = 42

    # 每种访问方法选取评分靠前的 top-k 个候选在采样表上真实物化校准
    CALIBRATION_TOP_K = 2
    # 采样表上每条查询重复 EXPLAIN ANALYZE 次数（取中位数）
    CALIBRATION_REPEATS = 2

    # 写开销采样测量（用于多维代价模型 C_ins / C_upd / C_del）
    ENABLE_WRITE_MEASUREMENT = True
    WRITE_BENCH_ROWS = 100

    # PostgreSQL 缺省页代价参考（使代理估计与优化器代价同量纲）
    SEQ_PAGE_COST = 1.0
    RANDOM_PAGE_COST = 4.0
    CPU_TUPLE_COST = 0.01
    CPU_INDEX_TUPLE_COST = 0.005


class SelectionConfig:
    """多维代价模型权重与贪心选择约束参数。"""

    # C_total(i, W) = α·C_storage(i) + β·C_build(i) + γ·C_maint(i, W)
    # 单位统一到 ms 等价量：C_storage 以 MB 计，C_build 以秒计，C_maint 以 ms 计
    ALPHA_STORAGE = 1.0
    BETA_BUILD = 5.0
    GAMMA_MAINT = 1.0

    # 从 pg_stat_user_tables 写速率折算写入行数时的默认评估窗口（秒）
    DEFAULT_EVAL_WINDOW_SEC = 3600.0

    # 最低正边际读收益门槛（ms），过滤极微弱噪声
    MIN_MARGINAL_BENEFIT_MS = 5.0

    # 预设写负载场景（评估周期内的 ins / upd / del 行数）
    WRITE_PRESETS = {
        "read-heavy": (1_000.0, 500.0, 200.0),
        "balanced": (50_000.0, 50_000.0, 10_000.0),
        "write-heavy": (500_000.0, 500_000.0, 100_000.0),
    }

    # 无采样测量时的兜底写放大系数、构建速率（ms / MB）与基准单行写代价（ms / row）
    WRITE_AMPLIFICATION = {
        "brin": 0.1,
        "btree": 1.0,
        "hash": 1.0,
        "spgist": 1.8,
        "gist": 2.0,
        "gin": 4.0,
    }
    FALLBACK_BUILD_MS_PER_MB = {
        "brin": 5.0,
        "btree": 25.0,
        "hash": 20.0,
        "spgist": 40.0,
        "gist": 60.0,
        "gin": 70.0,
    }
    FALLBACK_BASE_WRITE_MS_PER_ROW = 0.001

    @classmethod
    def get_write_amplification(cls, access_method: str) -> float:
        return cls.WRITE_AMPLIFICATION.get((access_method or "btree").lower(), 1.0)


class Config:
    # 默认连接串；优先读取环境变量 PG_DSN，亦可通过 CLI --dsn 覆盖
    DEFAULT_PG_DSN = (
        "dbname=materials_bench user=postgres password=yangshiming "
        "host=localhost port=5432"
    )
    PG_DSN = os.environ.get("PG_DSN", DEFAULT_PG_DSN)
    BENCH_TABLE = "materials_bench_v3"

    CandidateGen = CandidateGenConfig
    Calibration = CalibrationConfig
    Selection = SelectionConfig

    @classmethod
    def get_dsn(cls, dsn_override: Optional[str] = None) -> str:
        if dsn_override:
            return dsn_override
        return os.environ.get("PG_DSN", cls.PG_DSN)
