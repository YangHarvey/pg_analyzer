"""全局配置：数据库连接、热点阈值、Cost Model 参数。"""


class CostModelConfig:
    """Cost Model 相关的可调参数。全部支持敏感性分析。"""

    # ---- α：加速比的倒数（优化后耗时占原耗时的比例）----
    # 分两个维度：location（WHERE / SELECT）× 是否 containment 查询
    ALPHA_WHERE_CONTAINMENT = 0.10  # @> 类查询，shadow + btree index 加速最大
    ALPHA_WHERE_DEFAULT = 0.20      # 普通 WHERE 过滤
    ALPHA_SELECT_DEFAULT = 0.40     # SELECT 列表里的投影

    # ---- 维护成本权重 ----
    # C_WRITE：单位写入事件带来的维护耗时（ms 等价量）
    # 乘以字段写频率（次/秒）× 采样窗口（这里用 total_calls 作为 proxy）
    C_WRITE = 0.1
    # C_STORAGE_PER_ROW：每行存储一个 shadow column 的固定开销（ms 等价量）
    C_STORAGE_PER_ROW = 0.001

    # ---- 决策阈值 ----
    NET_BENEFIT_THRESHOLD = 1000.0   # materialize 的净收益门槛（ms）
    MATERIALIZE_MIN_CALLS = 30        # materialize 要求的最低调用次数（置信度）
    WATCH_MIN_CALLS = 5               # watch 要求的最低调用次数（过滤无效字段）

    # ---- 出现率估计策略 ----
    SMALL_TABLE_THRESHOLD = 10000     # 小于此行数则全表统计，否则采样
    PRESENCE_SAMPLE_PERCENT = 1.0     # 采样百分比（TABLESAMPLE SYSTEM）


class Config:
    PG_DSN = "dbname=postgres user=postgres password=yangshiming host=localhost port=5432"
    DEMO_ROW_COUNT = 10000
    POLL_INTERVAL = 60
    HOT_THRESHOLD = 1000
    MIN_CALLS = 10

    # Cost Model 配置聚合点
    CostModel = CostModelConfig
