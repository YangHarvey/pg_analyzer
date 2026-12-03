"""工作负载加载器：统一支持 SQL 文件与 pg_stat_statements 两种输入源。"""

import re
from pathlib import Path
from typing import List, Optional

from collector import fetch_query_stats
from models import WorkloadQuery

# 剥离 pg_stat_statements 中由 EXPLAIN (...) 包裹的查询前缀
_EXPLAIN_PREFIX = re.compile(
    r"^\s*EXPLAIN\s*(?:\([^)]*\))?\s*",
    re.IGNORECASE,
)

# 检测 pg_stat_statements 归一化后的参数占位符 $1 / $2
_PARAM_REF = re.compile(r"\$\d+")


def strip_explain_prefix(sql: str) -> str:
    """若 SQL 以 EXPLAIN (...) 开头，剥离前缀返回内层 SELECT。"""
    cleaned = _EXPLAIN_PREFIX.sub("", sql or "").strip()
    return cleaned.rstrip(";").strip()


def load_workload_from_sql_file(path: Path) -> List[WorkloadQuery]:
    """从 SQL 文件解析查询列表（保留完整字面量）。"""
    text = Path(path).read_text(encoding="utf-8")
    queries: List[WorkloadQuery] = []
    label = ""
    buf: List[str] = []

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") and "Q" in stripped and ":" in stripped:
            label = stripped.lstrip("-").strip()
            continue
        if stripped.startswith("--") or not stripped:
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmt = "\n".join(buf).strip()
            buf = []
            stmt = stmt.rstrip(";").strip()
            if stmt:
                qid = f"Q{len(queries) + 1}"
                queries.append(
                    WorkloadQuery(
                        qid=qid,
                        sql=stmt,
                        label=label or qid,
                        calls=1,
                        mean_exec_time_ms=0.0,
                        is_parameterized=bool(_PARAM_REF.search(stmt)),
                    )
                )
                label = ""

    return queries


def load_workload_from_pgss(
    conn,
    table_filter: Optional[str] = None,
) -> List[WorkloadQuery]:
    """从 pg_stat_statements 读取查询工作负载。

    自动剥离 EXPLAIN (...) 前缀，并按清理后的 SQL 文本去重合并频次。
    """
    stats = fetch_query_stats(conn)
    queries: List[WorkloadQuery] = []
    seen_sql = {}

    for st in stats:
        sql = strip_explain_prefix(st.query)
        if not sql or not re.match(r"^(?:/\*.*?\*/\s*)?SELECT\b", sql, re.IGNORECASE | re.DOTALL):
            continue
        if table_filter and table_filter.lower() not in sql.lower():
            continue

        norm_key = re.sub(r"\s+", " ", sql).strip()
        if norm_key in seen_sql:
            prev = seen_sql[norm_key]
            total_time = prev.mean_exec_time_ms * prev.calls + st.total_exec_time
            prev.calls += st.calls
            prev.mean_exec_time_ms = total_time / prev.calls if prev.calls else 0.0
            continue

        qid = f"pgss_{st.queryid}"
        wq = WorkloadQuery(
            qid=qid,
            sql=sql,
            label=f"{qid} ({norm_key[:64]}...)" if len(norm_key) > 64 else f"{qid} ({norm_key})",
            calls=max(st.calls, 1),
            mean_exec_time_ms=st.mean_exec_time,
            is_parameterized=bool(_PARAM_REF.search(sql)),
        )
        seen_sql[norm_key] = wq
        queries.append(wq)

    return queries
