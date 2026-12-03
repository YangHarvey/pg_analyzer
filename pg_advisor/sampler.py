"""采样沙箱与类型特定统计采集（服务 Phase 2 代理估计与多保真度采样校准）。

特性：
  - 使用 PostgreSQL 临时表（CREATE TEMP TABLE ... TABLESAMPLE SYSTEM (p) REPEATABLE (seed)）
    既保留块级物理行序（BRIN 物理相关性不失真），又对原表零写入、会话退出自动清理。
  - 在采样表上精确测量复杂谓词选择率 sel(q) 以及 GIN/GiST/BRIN 特定分布特征。
"""

import re
from typing import Dict, Optional, Tuple

from pglast import ast as pg_ast
from pglast.stream import RawStream

from .config import CalibrationConfig
from .models import TableStats, WorkloadQuery
from .parser import parse_sql


def rewrite_table_name(sql: str, orig_table: str, target_table: str) -> str:
    """将 SQL 或 DDL 中的表名安全替换为采样表名（仅替换完整标识符边界）。"""
    pattern = re.compile(rf"(?<![\w.]){re.escape(orig_table)}(?!\w)", re.IGNORECASE)
    return pattern.sub(target_table, sql)


def _extract_where_and_limit(sql: str) -> Tuple[Optional[str], Optional[int]]:
    """用 pglast 提取顶层 SELECT 的 WHERE 子句文本与 LIMIT 常量。"""
    try:
        stmts = parse_sql(sql)
    except Exception:
        return None, None
    if not stmts:
        return None, None
    st = stmts[0].stmt
    if isinstance(st, pg_ast.ExplainStmt):
        st = st.query
    if not isinstance(st, pg_ast.SelectStmt):
        return None, None

    where_sql: Optional[str] = None
    if st.whereClause is not None:
        try:
            where_sql = RawStream()(st.whereClause).strip()
        except Exception:
            where_sql = None

    limit_val: Optional[int] = None
    if isinstance(st.limitCount, pg_ast.A_Const) and not st.limitCount.isnull:
        if isinstance(st.limitCount.val, pg_ast.Integer):
            limit_val = int(st.limitCount.val.ival)

    return where_sql, limit_val


class SampleSandbox:
    """管理临时采样表生命周期、谓词选择率采样与访问方法统计特征提取。"""

    def __init__(
        self,
        conn,
        catalog: Dict[str, TableStats],
        sample_percent: float = CalibrationConfig.SAMPLE_PERCENT,
        seed: int = CalibrationConfig.SAMPLE_SEED,
    ):
        self.conn = conn
        self.catalog = catalog
        self.sample_percent = sample_percent
        self.seed = seed
        self._sample_tables: Dict[str, str] = {}
        self._sample_rows: Dict[str, int] = {}
        self._selectivity_cache: Dict[Tuple[str, str], float] = {}
        self._gin_stats_cache: Dict[Tuple[str, str], Dict[str, float]] = {}
        self._gist_stats_cache: Dict[Tuple[str, str], Dict[str, float]] = {}

    def __enter__(self) -> "SampleSandbox":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def sample_table_name(self, table_name: str) -> str:
        return f"_pga_sample_{table_name.lower()}"

    def sample_rows_for(self, table_name: str) -> int:
        return self._sample_rows.get(table_name.lower(), 0)

    @property
    def sample_rows_by_table(self) -> Dict[str, int]:
        return dict(self._sample_rows)

    def ensure_sample(self, table_name: str) -> str:
        """确保目标表已创建临时采样表并完成 ANALYZE，返回采样表名。"""
        tkey = table_name.lower()
        if tkey in self._sample_tables:
            return self._sample_tables[tkey]

        sname = self.sample_table_name(tkey)
        ts = self.catalog.get(tkey)
        full_rows = ts.reltuples if ts else 0

        with self.conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {sname}")
            if full_rows > 0 and full_rows <= 10_000 or self.sample_percent >= 100.0:
                cur.execute(f"CREATE TEMP TABLE {sname} AS SELECT * FROM {tkey}")
            else:
                cur.execute(
                    f"CREATE TEMP TABLE {sname} AS "
                    f"SELECT * FROM {tkey} TABLESAMPLE SYSTEM ({self.sample_percent}) "
                    f"REPEATABLE ({self.seed})"
                )
            cur.execute(f"ANALYZE {sname}")
            cur.execute(f"SELECT count(*) FROM {sname}")
            cnt = int(cur.fetchone()[0] or 0)
        self.conn.commit()

        self._sample_tables[tkey] = sname
        self._sample_rows[tkey] = cnt
        return sname

    def measure_selectivity(
        self,
        table_name: str,
        query: WorkloadQuery,
    ) -> float:
        """在采样表上执行 WHERE 计数以获取真实选择率 sel(q) ∈ [0, 1]。"""
        tkey = table_name.lower()
        ck = (tkey, query.qid)
        if ck in self._selectivity_cache:
            return self._selectivity_cache[ck]

        sname = self.ensure_sample(tkey)
        srows = self._sample_rows.get(tkey, 0)
        if srows <= 0:
            self._selectivity_cache[ck] = 0.05
            return 0.05

        ts = self.catalog.get(tkey)
        full_rows = ts.reltuples if (ts and ts.reltuples > 0) else srows

        # 参数化查询无法直接在采样表执行字面量计数，使用合理默认估计
        if query.is_parameterized:
            self._selectivity_cache[ck] = 0.05
            return 0.05

        where_sql, limit_val = _extract_where_and_limit(query.sql)
        if not where_sql:
            # 纯 ORDER BY ... LIMIT k 查询
            if limit_val is not None and full_rows > 0:
                sel = min(1.0, max(limit_val / float(full_rows), 1e-6))
            else:
                sel = 1.0
            self._selectivity_cache[ck] = sel
            return sel

        rewritten_where = rewrite_table_name(where_sql, tkey, sname)
        count_sql = f"SELECT count(*) FROM {sname} WHERE {rewritten_where}"
        with self.conn.cursor() as cur:
            try:
                cur.execute(count_sql)
                matched = int(cur.fetchone()[0] or 0)
                # 若命中 0 行（如高选择性点查未落入 1% 采样），给 1 / full_rows 下界避免 0 除
                if matched == 0:
                    sel = max(1.0 / float(max(full_rows, 1)), 1e-6)
                else:
                    sel = min(1.0, matched / float(srows))
            except Exception:
                self.conn.rollback()
                sel = 0.05

        self._selectivity_cache[ck] = sel
        return sel

    def measure_gin_stats(
        self,
        table_name: str,
        column: str,
        data_type: str,
    ) -> Dict[str, float]:
        """采集 GIN 校正特征：平均提取键数、近似元素基数。"""
        tkey = table_name.lower()
        ckey = column.lower()
        if (tkey, ckey) in self._gin_stats_cache:
            return self._gin_stats_cache[(tkey, ckey)]

        sname = self.ensure_sample(tkey)
        dt = (data_type or "").lower()
        stats = {"avg_keys_per_row": 3.0, "element_cardinality": 100.0}

        with self.conn.cursor() as cur:
            try:
                if dt.endswith("[]"):
                    cur.execute(
                        f"""
                        WITH sub AS (SELECT {ckey} AS arr FROM {sname} LIMIT 5000)
                        SELECT
                            COALESCE(AVG(COALESCE(array_length(arr, 1), 0)), 1.0),
                            COALESCE((SELECT count(DISTINCT e) FROM sub, unnest(arr) AS e), 10)
                        FROM sub
                        """
                    )
                    row = cur.fetchone()
                    if row:
                        stats["avg_keys_per_row"] = max(0.5, float(row[0] or 1.0))
                        stats["element_cardinality"] = max(1.0, float(row[1] or 10.0))
                elif dt in ("jsonb", "json"):
                    cur.execute(
                        f"""
                        WITH sub AS (SELECT {ckey} AS jb FROM {sname} LIMIT 2000),
                             kv AS (SELECT k FROM sub, LATERAL jsonb_object_keys(jb) AS k)
                        SELECT
                            COALESCE(AVG(GREATEST(1, length(jb::text) / 24.0)), 8.0),
                            COALESCE((SELECT count(DISTINCT k) FROM kv), 20)
                        FROM sub
                        """
                    )
                    row = cur.fetchone()
                    if row:
                        stats["avg_keys_per_row"] = max(1.0, float(row[0] or 8.0))
                        stats["element_cardinality"] = max(1.0, float(row[1] or 20.0))
                else:
                    # 文本 pg_trgm：按平均字符长度估算 trigram 键数
                    cur.execute(
                        f"""
                        WITH sub AS (SELECT {ckey}::text AS txt FROM {sname} LIMIT 5000)
                        SELECT
                            COALESCE(AVG(GREATEST(1, length(txt) + 1)), 12.0),
                            COALESCE(COUNT(DISTINCT left(txt, 3)), 50)
                        FROM sub
                        """
                    )
                    row = cur.fetchone()
                    if row:
                        stats["avg_keys_per_row"] = max(1.0, float(row[0] or 12.0))
                        stats["element_cardinality"] = max(1.0, float(row[1] or 50.0))
            except Exception:
                self.conn.rollback()

        self._gin_stats_cache[(tkey, ckey)] = stats
        return stats

    def measure_gist_stats(
        self,
        table_name: str,
        column: str,
        data_type: str,
    ) -> Dict[str, float]:
        """采集 GiST/SP-GiST 校正特征：区间平均跨度与全局重叠率估计。"""
        tkey = table_name.lower()
        ckey = column.lower()
        if (tkey, ckey) in self._gist_stats_cache:
            return self._gist_stats_cache[(tkey, ckey)]

        sname = self.ensure_sample(tkey)
        dt = (data_type or "").lower()
        stats = {"overlap_rate": 0.15, "bbox_quality": 0.85}

        if dt.endswith("range"):
            with self.conn.cursor() as cur:
                try:
                    cur.execute(
                        f"""
                        WITH sub AS (
                            SELECT lower({ckey})::double precision AS lo,
                                   upper({ckey})::double precision AS hi
                            FROM {sname}
                            WHERE NOT isempty({ckey})
                              AND lower({ckey}) IS NOT NULL
                              AND upper({ckey}) IS NOT NULL
                            LIMIT 5000
                        )
                        SELECT
                            AVG(GREATEST(hi - lo, 0)),
                            GREATEST(MAX(hi) - MIN(lo), 1e-6)
                        FROM sub
                        """
                    )
                    row = cur.fetchone()
                    if row and row[0] is not None and row[1] is not None:
                        avg_span = float(row[0])
                        total_span = float(row[1])
                        overlap = min(0.95, max(0.01, avg_span / total_span))
                        stats["overlap_rate"] = overlap
                        stats["bbox_quality"] = max(0.1, 1.0 - overlap)
                except Exception:
                    self.conn.rollback()

        self._gist_stats_cache[(tkey, ckey)] = stats
        return stats

    def close(self) -> None:
        """显式清理本次会话创建的全部临时采样表。"""
        if not self._sample_tables:
            return
        with self.conn.cursor() as cur:
            for sname in list(self._sample_tables.values()):
                try:
                    cur.execute(f"DROP TABLE IF EXISTS {sname}")
                except Exception:
                    self.conn.rollback()
        try:
            self.conn.commit()
        except Exception:
            self.conn.rollback()
        self._sample_tables.clear()
        self._sample_rows.clear()
