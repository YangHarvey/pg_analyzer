"""数据库元数据与统计信息采集（Phase 1）。

从系统目录收集：
  - pg_class：表页数 relpages、近似行数 reltuples、表字节大小
  - pg_attribute + pg_type：顶层列类型，以及复合类型子字段的递归类型解析
  - pg_stats：null_frac、avg_width、n_distinct、correlation
  - pg_index + pg_am：表上已有物理索引（供 what-if 评估选择性隐藏）
"""

from typing import Dict, Iterable, List, Optional, Set, Tuple

from .models import ColumnStats, ExistingIndexInfo, TableStats


def normalize_base_type(data_type: str) -> str:
    """将 PostgreSQL format_type 归一化为便于规则匹配的基类型名。"""
    ft = (data_type or "").lower().strip()
    if ft.endswith("[]"):
        ft = ft[:-2].strip()
    if "(" in ft:
        ft = ft.split("(", 1)[0].strip()
    if ft.startswith("timestamp"):
        return "timestamp"
    if ft in ("character varying", "varchar", "character", "char", "bpchar", "name"):
        return "text"
    if ft in ("integer", "int4", "int", "smallint", "int2", "bigint", "int8"):
        return "integer"
    if ft in ("double precision", "float8", "real", "float4", "numeric", "decimal"):
        return "numeric"
    return ft


def _load_composite_subfields(
    conn,
    typrelid: int,
    prefix: str = "",
    visited: Optional[Set[int]] = None,
) -> Dict[str, str]:
    """递归解析复合类型（typtype='c'）的子字段名与类型。"""
    if visited is None:
        visited = set()
    if typrelid in visited:
        return {}
    visited.add(typrelid)

    out: Dict[str, str] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                a.attname,
                format_type(a.atttypid, a.atttypmod) AS fmt_type,
                t.typtype,
                t.typrelid
            FROM pg_attribute a
            JOIN pg_type t ON t.oid = a.atttypid
            WHERE a.attrelid = %s
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY a.attnum
            """,
            (typrelid,),
        )
        rows = cur.fetchall()

    for attname, fmt_type, typtype, sub_typrelid in rows:
        path = f"{prefix}.{attname}" if prefix else attname
        out[path] = fmt_type
        if typtype == "c" and sub_typrelid:
            out.update(_load_composite_subfields(conn, int(sub_typrelid), path, visited))
    return out


def load_table_stats(
    conn,
    table_names: Iterable[str],
    schema: str = "public",
) -> Dict[str, TableStats]:
    """批量加载指定表的元数据、列统计与已有索引。"""
    names = sorted({t.lower() for t in table_names if t})
    if not names:
        return {}

    result: Dict[str, TableStats] = {}
    with conn.cursor() as cur:
        # 1. 表级统计
        cur.execute(
            """
            SELECT
                c.oid,
                c.relname,
                c.relpages,
                GREATEST(c.reltuples, 0)::bigint,
                pg_relation_size(c.oid)
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s
              AND c.relname = ANY(%s)
              AND c.relkind IN ('r', 'p', 'm')
            """,
            (schema, names),
        )
        table_oids: Dict[str, int] = {}
        for oid, relname, relpages, reltuples, heap_bytes in cur.fetchall():
            tname = relname.lower()
            table_oids[tname] = int(oid)
            result[tname] = TableStats(
                table_name=tname,
                relpages=int(relpages or 0),
                reltuples=int(reltuples or 0),
                heap_bytes=int(heap_bytes or 0),
            )

        if not table_oids:
            return result

        # 2. 列元数据 + 类型分类
        cur.execute(
            """
            SELECT
                c.relname,
                a.attname,
                format_type(a.atttypid, a.atttypmod) AS fmt_type,
                t.typtype,
                t.typcategory,
                t.typrelid
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_type t ON t.oid = a.atttypid
            WHERE c.oid = ANY(%s)
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY c.relname, a.attnum
            """,
            (list(table_oids.values()),),
        )
        composite_jobs: List[Tuple[str, str, int]] = []
        for relname, attname, fmt_type, typtype, typcategory, typrelid in cur.fetchall():
            tname = relname.lower()
            cname = attname.lower()
            ft_lower = (fmt_type or "").lower()
            is_array = ft_lower.endswith("[]") or typcategory == "A"
            is_range = typtype == "r" or ft_lower.endswith("range")
            is_jsonb = ft_lower in ("jsonb", "json")
            is_composite = typtype == "c"
            col_stats = ColumnStats(
                table_name=tname,
                column_name=cname,
                data_type=fmt_type,
                base_type=normalize_base_type(fmt_type),
                is_array=is_array,
                is_jsonb=is_jsonb,
                is_range=is_range,
                is_composite=is_composite,
            )
            result[tname].columns[cname] = col_stats
            if is_composite and typrelid:
                composite_jobs.append((tname, cname, int(typrelid)))

        # 3. 复合类型子字段递归解析
        for tname, cname, typrelid in composite_jobs:
            result[tname].columns[cname].subfields = _load_composite_subfields(conn, typrelid)

        # 4. pg_stats 列分布统计
        cur.execute(
            """
            SELECT
                tablename,
                attname,
                null_frac,
                avg_width,
                n_distinct,
                correlation
            FROM pg_stats
            WHERE schemaname = %s
              AND tablename = ANY(%s)
            """,
            (schema, list(result.keys())),
        )
        for tablename, attname, null_frac, avg_width, n_distinct, correlation in cur.fetchall():
            tname = tablename.lower()
            cname = attname.lower()
            col = result.get(tname, None)
            if col is None or cname not in col.columns:
                continue
            cs = col.columns[cname]
            cs.null_frac = float(null_frac or 0.0)
            cs.avg_width = int(avg_width or 0)
            cs.n_distinct = float(n_distinct or 0.0)
            cs.correlation = float(correlation) if correlation is not None else None

        # 5. 表上已有物理索引
        cur.execute(
            """
            SELECT
                t.relname AS table_name,
                i.oid AS index_oid,
                i.relname AS index_name,
                am.amname AS access_method,
                pg_get_indexdef(i.oid) AS indexdef
            FROM pg_index ix
            JOIN pg_class t ON t.oid = ix.indrelid
            JOIN pg_class i ON i.oid = ix.indexrelid
            JOIN pg_am am ON am.oid = i.relam
            WHERE t.oid = ANY(%s)
            ORDER BY i.relname
            """,
            (list(table_oids.values()),),
        )
        for tname, idx_oid, idx_name, amname, indexdef in cur.fetchall():
            ts = result.get(tname.lower())
            if ts is not None:
                ts.existing_indexes.append(
                    ExistingIndexInfo(
                        oid=int(idx_oid),
                        index_name=idx_name,
                        access_method=amname.lower(),
                        indexdef=indexdef,
                    )
                )

    return result


def resolve_field_type(
    catalog: Optional[Dict[str, TableStats]],
    table_name: str,
    column: str,
    field_path: str = "",
) -> str:
    """从 catalog 中查找列或复合类型子字段的静态类型。"""
    if not catalog:
        return ""
    ts = catalog.get(table_name.lower())
    if ts is None:
        return ""
    cs = ts.columns.get(column.lower())
    if cs is None:
        return ""
    if not field_path:
        return cs.data_type
    if cs.is_composite:
        return cs.subfields.get(field_path.lower(), "")
    if cs.is_jsonb:
        return "text"
    return cs.data_type
