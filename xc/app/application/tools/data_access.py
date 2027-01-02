"""通用数据层发现与只读直查工具（data_catalog / data_query / data_sql）。

无需模块预声明固定查询接口，即可发现运行时业务库、宿主库与本地 SQLite 库的真实表结构，
并以只读 SQL 查询全部字段与全部记录。只读约束由 SQL 校验、SQLite 只读连接/PRAGMA query_only、
PostgreSQL READ ONLY 事务三层共同保证。
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.utils.json_safe import json_safe

DATA_TOOL_IDS = frozenset({"data_catalog", "data_query", "data_sql"})
DATA_TOOL_ACTION = "query"
_SOURCE_TTL_SECONDS = 5.0
_TABLES_TTL_SECONDS = 15.0
_ROW_COUNT_CAP = 50000

_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "target", "__pycache__", ".mypy_cache",
    ".pytest_cache", "dist", "build", ".cache", "models", ".idea", ".vscode",
})
_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_URL_ENV_KEYS = (
    "XCAGI_DATABASE_URL", "DATABASE_URL", "XCAGI_DESKTOP_DATABASE_URL",
    "HOST_DATABASE_URL", "POSTGRES_URL",
)
_READ_PRAGMAS = frozenset({
    "table_info", "table_xinfo", "table_list", "index_list", "index_info", "index_xinfo",
    "foreign_key_list", "foreign_key_check", "integrity_check", "quick_check", "database_list",
    "schema_version", "user_version", "compile_options", "encoding", "page_count",
    "freelist_count", "cache_size", "journal_mode",
})
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|ATTACH|DETACH|REINDEX|VACUUM|"
    r"GRANT|REVOKE|COPY|CALL|DO|EXEC|EXECUTE|MERGE|LOAD|INTO|SET|RESET|BEGIN|COMMIT|ROLLBACK|"
    r"SAVEPOINT|LOCK|LISTEN|UNLISTEN|NOTIFY|DISCARD|DEALLOCATE|PREPARE)\b"
    r"|\bREPLACE\b(?!\s*\()"
    r"|\bFOR\s+(?:UPDATE|SHARE)\b"
    r"|\b(?:pg_write_file|lo_import|lo_export|xp_cmdshell)\b",
    re.IGNORECASE,
)

_SOURCES_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_TABLES_CACHE: dict[str, tuple[float, list[dict[str, Any]], str | None]] = {}
_ENGINES: dict[str, Any] = {}
_LOCK = threading.RLock()


def is_data_tool(tool_id: str) -> bool:
    return tool_id in DATA_TOOL_IDS


def clear_data_access_cache() -> None:
    """清空数据源与表结构缓存（新增库或表结构变更后立即可见）。"""
    global _SOURCES_CACHE
    with _LOCK:
        _SOURCES_CACHE = None
        _TABLES_CACHE.clear()


def _clean_source_id(raw: str) -> str:
    value = re.sub(r"[^\w.-]+", "_", str(raw or "").strip(), flags=re.UNICODE).strip("_.")
    return value or "db"


def _quote_ident(name: str, dialect: str = "sqlite") -> str:
    if dialect == "mysql":
        return "`" + str(name).replace("`", "``") + "`"
    return '"' + str(name).replace('"', '""') + '"'


def _url_from_bind(bind: Any) -> Any | None:
    url = getattr(bind, "url", None)
    if url is None and hasattr(bind, "engine"):
        url = getattr(bind.engine, "url", None)
    return url


def _engine_for_url(url: str):
    with _LOCK:
        cached = _ENGINES.get(url)
        if cached is not None:
            return cached
        parsed = make_url(url)
        kwargs: dict[str, Any] = {"pool_pre_ping": True, "pool_size": 2, "max_overflow": 2}
        if parsed.drivername.startswith("sqlite"):
            kwargs = {"pool_pre_ping": True}
        elif parsed.drivername.startswith("postgresql") or parsed.drivername.startswith("mysql"):
            kwargs["connect_args"] = {"connect_timeout": 3}
        engine = create_engine(url, **kwargs)
        _ENGINES[url] = engine
        return engine


def _session_engine(factory: Any) -> Any | None:
    session = factory()
    try:
        bind = session.get_bind()
        return getattr(bind, "engine", bind)
    finally:
        session.close()


def _scan_sqlite_files(roots: list[tuple[Path, int, int]], explicit: list[Path]) -> list[Path]:
    found: dict[str, Path] = {}
    for path in explicit:
        candidate = path.expanduser().resolve()
        if candidate.is_file():
            found[str(candidate)] = candidate
    priority_names = {"mod-workspaces", "data", "dbs", "db", "mod_dbs", "sqlite", "databases"}
    for raw_root, max_depth, max_files in roots:
        try:
            base = raw_root.expanduser().resolve()
        except OSError:
            continue
        if not base.is_dir():
            continue
        stack: list[tuple[Path, int]] = [(base, 0)]
        budget = max_files
        while stack and budget > 0:
            current, depth = stack.pop()
            try:
                entries = sorted(
                    current.iterdir(),
                    key=lambda p: (0 if p.name in priority_names else 1, p.name),
                    reverse=True,
                )
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if name in _SKIP_DIRS or name.startswith(".") or name == "tests":
                    continue
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir():
                        if depth < max_depth:
                            stack.append((entry, depth + 1))
                    elif entry.suffix.lower() in _DB_SUFFIXES and entry.is_file():
                        resolved = entry.resolve()
                        key = str(resolved)
                        if key not in found:
                            if entry.stat().st_size <= 0:
                                continue
                            found[key] = resolved
                            budget -= 1
                            if budget <= 0:
                                break
                except OSError:
                    continue
    return list(found.values())


def _discover_sources(force: bool = False) -> list[dict[str, Any]]:
    global _SOURCES_CACHE
    now = time.monotonic()
    with _LOCK:
        if not force and _SOURCES_CACHE is not None and now - _SOURCES_CACHE[0] < _SOURCE_TTL_SECONDS:
            return _SOURCES_CACHE[1]

        sources: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        seen_engine_urls: set[str] = set()
        seen_paths: set[str] = set()

        def add_engine(engine: Any, preferred: str, label: str) -> dict[str, Any] | None:
            url_obj = getattr(engine, "url", None)
            raw_url = url_obj.render_as_string(hide_password=False) if url_obj is not None else str(engine)
            safe_url = url_obj.render_as_string(hide_password=True) if url_obj is not None else str(engine)
            dialect = str(getattr(getattr(engine, "dialect", None), "name", "sql"))
            if raw_url in seen_engine_urls:
                return None
            seen_engine_urls.add(raw_url)
            sid = _clean_source_id(preferred)
            if sid in used_ids:
                sid = f"{sid}_{hashlib.sha1(raw_url.encode()).hexdigest()[:6]}"
            used_ids.add(sid)
            source = {
                "source_id": sid,
                "label": label,
                "kind": "sqlalchemy",
                "dialect": dialect,
                "engine": engine,
                "url": safe_url,
            }
            database = url_obj.database if url_obj is not None else None
            if dialect == "sqlite" and database and database != ":memory:":
                file_path = str(Path(database).expanduser().resolve())
                source["path"] = file_path
                seen_paths.add(file_path)
            sources.append(source)
            return source

        try:
            from app.db import SessionLocal

            engine = _session_engine(SessionLocal)
            if engine is not None:
                add_engine(engine, "main", "主业务数据库（SessionLocal）")
        except Exception:  # noqa: BLE001
            pass
        try:
            from app.db import HostSessionLocal

            engine = _session_engine(HostSessionLocal)
            if engine is not None:
                add_engine(engine, "host", "宿主基础数据库（HostSessionLocal）")
        except Exception:  # noqa: BLE001
            pass

        roots: list[tuple[Path, int, int]] = []
        explicit: list[Path] = []
        for key in _URL_ENV_KEYS:
            raw_url = (os.environ.get(key) or "").strip()
            if not raw_url:
                continue
            try:
                parsed = make_url(raw_url)
                raw_norm = parsed.render_as_string(hide_password=False)
                if raw_norm not in seen_engine_urls:
                    engine = _engine_for_url(raw_url)
                    label_name = parsed.database or key.lower()
                    add_engine(engine, f"env_{label_name}", f"环境变量 {key} 数据库")
            except Exception:  # noqa: BLE001
                continue

        def collect_root(raw: str | None, depth: int = 4, budget: int = 500) -> None:
            if raw and str(raw).strip():
                roots.append((Path(str(raw).strip()), depth, budget))

        for extra_root in (os.environ.get("XCAGI_DATA_ACCESS_ROOTS") or "").split(os.pathsep):
            collect_root(extra_root, depth=4, budget=800)
        collect_root(os.environ.get("XCAGI_DATA_DIR"), depth=4, budget=600)
        collect_root(os.environ.get("XCAGI_DESKTOP_USER_DATA_DIR"), depth=4, budget=600)
        try:
            from app.utils.path_io.path_utils import get_app_data_dir

            collect_root(str(get_app_data_dir()), depth=4, budget=600)
        except Exception:  # noqa: BLE001
            pass
        collect_root(os.environ.get("WORKSPACE_ROOT"), depth=2, budget=300)
        try:
            from app.infrastructure.workspace import workspace_root

            ws_base = workspace_root()
            collect_root(str(ws_base / "mod-workspaces"), depth=3, budget=800)
            collect_root(str(ws_base / "traditional_workspace"), depth=3, budget=400)
        except Exception:  # noqa: BLE001
            pass
        cwd = Path.cwd()
        collect_root(str(cwd), depth=0, budget=50)
        collect_root(str(cwd / "data"), depth=2, budget=200)
        for source in list(sources):
            db_path = source.get("path")
            if db_path:
                parent = Path(db_path).parent
                collect_root(str(parent), depth=1, budget=150)

        for raw_extra in re.split(r"[,\n" + re.escape(os.pathsep) + r"]", os.environ.get("XCAGI_EXTRA_DB_PATHS") or ""):
            if raw_extra.strip():
                explicit.append(Path(raw_extra.strip()))

        seen_roots: set[str] = set()
        unique_roots: list[tuple[Path, int, int]] = []
        for item in roots:
            key = str(item[0].expanduser())
            if key not in seen_roots:
                seen_roots.add(key)
                unique_roots.append(item)

        for path in _scan_sqlite_files(unique_roots, explicit):
            resolved = str(path)
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            sid = _clean_source_id(path.stem)
            if sid in used_ids or sid in {"main", "host"}:
                sid = f"{sid}_{hashlib.sha1(resolved.encode()).hexdigest()[:6]}"
            used_ids.add(sid)
            sources.append({
                "source_id": sid,
                "label": f"SQLite 库 {path.name}",
                "kind": "sqlite",
                "dialect": "sqlite",
                "path": resolved,
                "url": resolved,
            })

        _SOURCES_CACHE = (now, sources)
        return sources


def _source_brief(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_id": source["source_id"],
        "label": source["label"],
        "dialect": source["dialect"],
        "url": source["url"],
    }


def _sqlite_uri_ro(path: str) -> str:
    return Path(path).resolve().as_uri() + "?" + urlencode({"mode": "ro"})


def _open_sqlite_ro(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(_sqlite_uri_ro(path), uri=True, timeout=0.8)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 800")
    return conn


def _strip_sql_comments_and_literals(sql: str) -> str:
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i + 2)
            i = n if end < 0 else end + 1
            out.append(" ")
            continue
        if ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
            continue
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("''")
            continue
        if ch == '"':
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append('""')
            continue
        if ch == "$":
            match = re.match(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$", sql[i:])
            if match:
                tag = match.group(0)
                end = sql.find(tag, i + len(tag))
                if end >= 0:
                    i = end + len(tag)
                    out.append("''")
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def assert_read_only_sql(sql: str, dialect: str = "sqlite") -> str:
    """只允许单条 SELECT / WITH 或只读 PRAGMA，拒绝多语句、写操作与锁行。"""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("sql 不能为空")
    original = sql.strip()
    while original.endswith(";"):
        original = original[:-1].rstrip()
    cleaned = _strip_sql_comments_and_literals(original).strip()
    while cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned or not original:
        raise ValueError("sql 不能为空")
    if ";" in cleaned:
        raise ValueError("只允许单条只读查询，不允许分号分隔的多条语句")
    first = re.match(r"^([A-Za-z]+)", cleaned)
    keyword = first.group(1).upper() if first else ""
    if keyword == "PRAGMA":
        if dialect != "sqlite":
            raise ValueError("PRAGMA 仅允许在 SQLite 数据源使用")
        match = re.match(r"^PRAGMA\s+(?:[A-Za-z0-9_]+\.)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(\s*([^)]*?)\s*\))?$", cleaned, re.IGNORECASE)
        if not match or match.group(1).lower() not in _READ_PRAGMAS:
            raise ValueError("仅允许只读白名单 PRAGMA 查询")
        return original
    if keyword not in {"SELECT", "WITH"}:
        raise ValueError(f"仅允许只读 SELECT/WITH 查询，不允许 {keyword or '该'} 语句")
    if _FORBIDDEN_SQL_RE.search(cleaned):
        raise ValueError("SQL 包含非只读关键字或锁行子句（FOR UPDATE/写操作）")
    return original


def _count_rows_sql(table_ref: str, dialect: str) -> str:
    return (
        f"SELECT COUNT(*) AS c FROM (SELECT 1 FROM {table_ref} "
        f"LIMIT {_ROW_COUNT_CAP + 1}) AS _xc_probe"
    )


def _tables_for_source(source: dict[str, Any], refresh: bool = False, with_counts: bool = False) -> tuple[list[dict[str, Any]], str | None]:
    cache_key = f"{source['source_id']}|{source.get('url') or source.get('path')}|{int(with_counts)}"
    now = time.monotonic()
    with _LOCK:
        cached = _TABLES_CACHE.get(cache_key)
        if not refresh and cached is not None and now - cached[0] < _TABLES_TTL_SECONDS:
            return cached[1], cached[2]

    tables: list[dict[str, Any]] = []
    error: str | None = None
    sid = source["source_id"]
    try:
        if source["kind"] == "sqlite":
            conn = _open_sqlite_ro(source["path"])
            try:
                rows = conn.execute(
                    "SELECT name, type FROM sqlite_master "
                    "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
                for name, obj_type in rows:
                    escaped = str(name).replace('"', '""')
                    info = conn.execute(f'PRAGMA table_info("{escaped}")').fetchall()
                    columns = [
                        {
                            "name": col[1],
                            "type": col[2] or "",
                            "pk": bool(col[5]),
                            "nullable": not bool(col[3]),
                        }
                        for col in info
                    ]
                    row_count = None
                    exact = True
                    if with_counts:
                        try:
                            cnt_row = conn.execute(
                                _count_rows_sql(f'"{escaped}"', "sqlite")
                            ).fetchone()
                            raw_cnt = int(cnt_row[0]) if cnt_row else 0
                            exact = raw_cnt <= _ROW_COUNT_CAP
                            row_count = min(raw_cnt, _ROW_COUNT_CAP)
                        except Exception:  # noqa: BLE001
                            pass
                    tables.append({
                        "source_id": sid,
                        "schema": "",
                        "name": name,
                        "table": name,
                        "full_name": f"{sid}.{name}",
                        "kind": obj_type,
                        "row_count": row_count,
                        "row_count_exact": exact,
                        "columns": columns,
                    })
            finally:
                conn.close()
        else:
            engine = source["engine"]
            dialect = source["dialect"]
            with engine.connect() as conn:
                if dialect == "postgresql":
                    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                    conn.exec_driver_sql("SET LOCAL statement_timeout = 10000")
                if dialect == "sqlite":
                    raw_tables = conn.exec_driver_sql(
                        "SELECT name, type FROM sqlite_master "
                        "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    ).fetchall()
                    for name, obj_type in raw_tables:
                        quoted = _quote_ident(name, dialect)
                        info = conn.exec_driver_sql(f"PRAGMA table_info({quoted})").fetchall()
                        columns = [
                            {"name": col[1], "type": col[2] or "", "pk": bool(col[5]), "nullable": not bool(col[3])}
                            for col in info
                        ]
                        row_count = None
                        if with_counts:
                            cnt_row = conn.exec_driver_sql(_count_rows_sql(quoted, dialect)).fetchone()
                            row_count = min(int(cnt_row[0]) if cnt_row else 0, _ROW_COUNT_CAP)
                        tables.append({
                            "source_id": sid, "schema": "", "name": name, "table": name,
                            "full_name": f"{sid}.{name}", "kind": obj_type,
                            "row_count": row_count,
                            "row_count_exact": row_count is not None,
                            "columns": columns,
                        })
                else:
                    t_rows = conn.execute(text(
                        "SELECT table_schema, table_name, table_type FROM information_schema.tables "
                        "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
                        "AND table_type IN ('BASE TABLE', 'VIEW') ORDER BY table_schema, table_name"
                    )).fetchall()
                    c_rows = conn.execute(text(
                        "SELECT table_schema, table_name, column_name, data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
                        "ORDER BY table_schema, table_name, ordinal_position"
                    )).fetchall()
                    pk_set: set[tuple[str, str, str]] = set()
                    try:
                        pk_rows = conn.execute(text(
                            "SELECT tc.table_schema, tc.table_name, kcu.column_name "
                            "FROM information_schema.table_constraints tc "
                            "JOIN information_schema.key_column_usage kcu "
                            "ON tc.constraint_name = kcu.constraint_name "
                            "AND tc.table_schema = kcu.table_schema "
                            "WHERE tc.constraint_type = 'PRIMARY KEY'"
                        )).fetchall()
                        pk_set = {(r[0], r[1], r[2]) for r in pk_rows}
                    except Exception:  # noqa: BLE001
                        pass
                    cols_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
                    for schema, tname, cname, ctype, nullable in c_rows:
                        cols_map.setdefault((schema, tname), []).append({
                            "name": cname, "type": ctype or "",
                            "pk": (schema, tname, cname) in pk_set,
                            "nullable": str(nullable).upper() != "NO",
                        })
                    for schema, tname, obj_type in t_rows:
                        display = f"{schema}.{tname}" if schema not in ("public", "main", "") else tname
                        quoted = f"{_quote_ident(schema, dialect)}.{_quote_ident(tname, dialect)}"
                        row_count, exact = None, True
                        if with_counts:
                            try:
                                cnt_row = conn.exec_driver_sql(_count_rows_sql(quoted, dialect)).fetchone()
                                raw_cnt = int(cnt_row[0]) if cnt_row else 0
                                exact = raw_cnt <= _ROW_COUNT_CAP
                                row_count = min(raw_cnt, _ROW_COUNT_CAP)
                            except Exception:  # noqa: BLE001
                                conn.rollback()
                                if dialect == "postgresql":
                                    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                        tables.append({
                            "source_id": sid, "schema": schema, "name": tname, "table": display,
                            "full_name": f"{sid}.{display}", "kind": "view" if "VIEW" in str(obj_type) else "table",
                            "row_count": row_count, "row_count_exact": exact,
                            "columns": cols_map.get((schema, tname), []),
                        })
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {str(exc)[:300]}"

    with _LOCK:
        _TABLES_CACHE[cache_key] = (time.monotonic(), tables, error)
    return tables, error


def _resolve_source(source_id: str | None, sources: list[dict[str, Any]]) -> dict[str, Any]:
    if not sources:
        raise LookupError("未发现在线数据源")
    if source_id:
        for source in sources:
            if source["source_id"] == source_id:
                return source
        raise KeyError(source_id)
    for source in sources:
        if source["source_id"] == "main":
            return source
    return sources[0]


def _match_table_in_source(source: dict[str, Any], ref: str, refresh: bool = False) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    tables, _ = _tables_for_source(source, refresh=refresh)
    ref_clean = ref.strip().strip('"').strip("`")
    exact = [t for t in tables if t["name"] == ref_clean or t["table"] == ref_clean]
    if not exact:
        low = ref_clean.casefold()
        exact = [t for t in tables if t["name"].casefold() == low or t["table"].casefold() == low]
    if not exact and "." in ref_clean:
        schema_part, name_part = ref_clean.rsplit(".", 1)
        exact = [
            t for t in tables
            if (t["schema"] or "") == schema_part and t["name"] == name_part
        ]
    return [(source, t) for t in exact]


def _resolve_table(params: dict[str, Any], refresh: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    sources = _discover_sources(force=refresh)
    raw_table = str(params.get("table") or "").strip()
    source_id = str(params.get("source_id") or "").strip() or None
    if not raw_table:
        raise ValueError("table 参数不能为空")

    candidate_sources = sources
    parts = raw_table.split(".")
    if source_id:
        candidate_sources = [s for s in sources if s["source_id"] == source_id]
        if not candidate_sources:
            raise KeyError(f"数据源 {source_id} 不存在，可用数据源: {[s['source_id'] for s in sources]}")
        if parts[0] == source_id:
            raw_table = ".".join(parts[1:])
    else:
        prefixed = [s for s in sources if s["source_id"] == parts[0]]
        if prefixed and len(parts) >= 2:
            candidate_sources = prefixed
            raw_table = ".".join(parts[1:])

    matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for source in candidate_sources:
        matches.extend(_match_table_in_source(source, raw_table, refresh=refresh))
    # 若 schema.table 跨库同名仍可能多条，返回候选让模型指定 source_id
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        candidates = [t["full_name"] for _, t in matches][:30]
        raise ValueError("AMBIGUOUS:" + candidates.__repr__())

    leaf = raw_table.rsplit(".", 1)[-1].casefold()
    suggestions: list[str] = []
    for source in candidate_sources:
        tables, _ = _tables_for_source(source, refresh=refresh)
        for t in tables:
            if leaf and leaf in t["name"].casefold():
                suggestions.append(t["full_name"])
                if len(suggestions) >= 20:
                    break
        if len(suggestions) >= 20:
            break
    raise LookupError(
        f"未找到表 {params.get('table')!r}（数据源 {[s['source_id'] for s in candidate_sources]}）。"
        f"相近表: {suggestions}。请先调用 data_catalog 搜索表名与字段。"
    )


def _build_where(raw_where: Any, valid_columns: set[str], dialect: str, binds: dict[str, Any]) -> list[str]:
    clauses: list[str] = []

    def add_bind(value: Any) -> str:
        key = f"p{len(binds)}"
        binds[key] = value
        return f":{key}"

    def col_sql(col: Any) -> str:
        name = str(col or "").strip().strip('"').strip("`")
        if name not in valid_columns:
            raise ValueError(f"未知字段 {name!r}，可选字段: {sorted(valid_columns)}")
        return _quote_ident(name, dialect)

    def op_clause(quoted: str, op: str, value: Any) -> str:
        norm = str(op or "eq").strip().lower()
        if norm in {"eq", "="}:
            return f"{quoted} IS NULL" if value is None else f"{quoted} = {add_bind(value)}"
        if norm in {"ne", "neq", "!="}:
            return f"{quoted} IS NOT NULL" if value is None else f"{quoted} <> {add_bind(value)}"
        if norm in {"gt", ">"}:
            return f"{quoted} > {add_bind(value)}"
        if norm in {"gte", "ge", ">="}:
            return f"{quoted} >= {add_bind(value)}"
        if norm in {"lt", "<"}:
            return f"{quoted} < {add_bind(value)}"
        if norm in {"lte", "le", "<="}:
            return f"{quoted} <= {add_bind(value)}"
        if norm in {"in", "not_in", "notin"}:
            values = list(value) if isinstance(value, (list, tuple, set)) else [value]
            if not values:
                return "1 = 0" if norm == "in" else "1 = 1"
            marks = ", ".join(add_bind(v) for v in values)
            keyword = "IN" if norm == "in" else "NOT IN"
            return f"{quoted} {keyword} ({marks})"
        if norm in {"like", "not_like"}:
            pattern = str(value)
            return f"{quoted} {'LIKE' if norm == 'like' else 'NOT LIKE'} {add_bind(pattern)}"
        if norm in {"contains", "icontains"}:
            return f"{quoted} LIKE {add_bind('%' + str(value) + '%')}"
        if norm == "startswith":
            return f"{quoted} LIKE {add_bind(str(value) + '%')}"
        if norm == "endswith":
            return f"{quoted} LIKE {add_bind('%' + str(value))}"
        if norm == "is_null":
            return f"{quoted} IS NULL"
        if norm == "is_not_null":
            return f"{quoted} IS NOT NULL"
        if norm == "between" and isinstance(value, (list, tuple)) and len(value) == 2:
            return f"{quoted} BETWEEN {add_bind(value[0])} AND {add_bind(value[1])}"
        raise ValueError(f"不支持的过滤操作符 {op!r}")

    def apply_condition(col: Any, cond: Any) -> None:
        quoted = col_sql(col)
        if isinstance(cond, dict):
            for sub_op, sub_val in cond.items():
                clauses.append(op_clause(quoted, str(sub_op), sub_val))
        elif isinstance(cond, (list, tuple)):
            clauses.append(op_clause(quoted, "in", cond))
        else:
            clauses.append(op_clause(quoted, "eq", cond))

    if isinstance(raw_where, dict):
        for col, cond in raw_where.items():
            if str(col) in {"$or", "or"} and isinstance(cond, list):
                branches = []
                for item in cond:
                    if isinstance(item, dict):
                        sub = _build_where(item, valid_columns, dialect, binds)
                        if sub:
                            branches.append("(" + " AND ".join(sub) + ")")
                if branches:
                    clauses.append("(" + " OR ".join(branches) + ")")
                continue
            apply_condition(col, cond)
    elif isinstance(raw_where, list):
        for item in raw_where:
            if not isinstance(item, dict):
                raise ValueError("where 数组元素必须是对象 {field, op, value}")
            col = item.get("column") or item.get("field") or item.get("name")
            op = str(item.get("op") or item.get("operator") or "eq").lower()
            if op not in {"is_null", "is_not_null"} and "value" not in item:
                raise ValueError(f"过滤条件缺少 value: {item}")
            clauses.append(op_clause(col_sql(col), op, item.get("value")))
    elif raw_where is not None and str(raw_where).strip():
        raise ValueError("where 必须是 JSON 对象或条件数组，复杂 SQL 请使用 data_sql")
    return clauses


def _build_order_by(raw_order: Any, valid_columns: set[str], dialect: str) -> str:
    if raw_order is None or raw_order == "":
        return ""
    items: list[str] = []
    if isinstance(raw_order, str):
        items = [part.strip() for part in raw_order.split(",") if part.strip()]
    elif isinstance(raw_order, dict):
        items = [f"{k} {v}" for k, v in raw_order.items()]
    elif isinstance(raw_order, list):
        items = [str(part).strip() for part in raw_order if str(part).strip()]
    parts: list[str] = []
    for item in items:
        tokens = item.split()
        col = tokens[0].strip('"').strip("`")
        if col not in valid_columns:
            raise ValueError(f"order_by 含未知字段 {col!r}，可选字段: {sorted(valid_columns)}")
        direction = tokens[1].upper() if len(tokens) > 1 else "ASC"
        if direction not in {"ASC", "DESC"} or len(tokens) > 2:
            raise ValueError(f"order_by 排序方向无效: {item!r}（仅支持 ASC/DESC）")
        parts.append(f"{_quote_ident(col, dialect)} {direction}")
    return ", ".join(parts)


def _execute_on_source(
    source: dict[str, Any], sql: str, binds: dict[str, Any] | None = None, limit_rows: int | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    if source["kind"] == "sqlite":
        conn = _open_sqlite_ro(source["path"])
        try:
            cur = conn.execute(sql, binds or {})
            if cur.description is None:
                return [], []
            cols = [d[0] for d in cur.description]
            raw_rows = cur.fetchall() if limit_rows is None else cur.fetchmany(limit_rows + 1)
            rows = [json_safe(dict(zip(cols, row))) for row in raw_rows]
            return cols, rows
        finally:
            conn.close()

    engine = source["engine"]
    dialect = source["dialect"]
    with engine.connect() as conn:
        try:
            if dialect == "postgresql":
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                conn.exec_driver_sql("SET LOCAL statement_timeout = 15000")
            result = conn.execute(text(sql), binds or {}) if binds is not None else conn.exec_driver_sql(sql)
            if not result.returns_rows:
                return [], []
            cols = list(result.keys())
            if limit_rows is None:
                rows = [json_safe(dict(r)) for r in result.mappings().all()]
            else:
                rows = [json_safe(dict(r)) for r in result.mappings().fetchmany(limit_rows + 1)]
            return cols, rows
        finally:
            conn.rollback()


def data_catalog(params: dict[str, Any], context: dict[str, Any] | None = None) -> dict[str, Any]:
    del context
    refresh = bool(params.get("refresh") or False)
    if refresh:
        clear_data_access_cache()
    sources = _discover_sources(force=refresh)
    source_filter = str(params.get("source_id") or "").strip() or None
    term = str(params.get("query") or "").strip().casefold()
    include_columns = params.get("include_columns") is not False
    include_row_counts = bool(params.get("include_row_counts") or False)
    limit = max(1, min(int(params.get("limit") or 200), 1000))
    offset = max(0, int(params.get("offset") or 0))

    target_sources = sources
    if source_filter:
        target_sources = [s for s in sources if s["source_id"] == source_filter]
        if not target_sources:
            return {
                "success": False,
                "error_code": "source_not_found",
                "message": f"数据源 {source_filter!r} 不存在",
                "available_sources": [_source_brief(s) for s in sources],
            }
    elif len(target_sources) > 160:
        engines = [s for s in target_sources if s["kind"] == "sqlalchemy"][:40]
        files = [s for s in target_sources if s["kind"] == "sqlite"][:120]
        target_sources = engines + files

    source_infos: list[dict[str, Any]] = []
    all_tables: list[dict[str, Any]] = []
    for source in target_sources:
        tables, error = _tables_for_source(source, refresh=refresh, with_counts=include_row_counts)
        info = _source_brief(source)
        info["table_count"] = len(tables)
        if error:
            info["error"] = error
        source_infos.append(info)
        for t in tables:
            if term:
                hay = " ".join([
                    t["source_id"], t["name"], t["table"], t["full_name"],
                    " ".join(c["name"] for c in t["columns"]),
                ]).casefold()
                if term not in hay:
                    continue
            if include_columns:
                all_tables.append(t)
            else:
                slim = {k: v for k, v in t.items() if k != "columns"}
                slim["column_count"] = len(t["columns"])
                slim["column_names"] = [c["name"] for c in t["columns"]]
                all_tables.append(slim)

    total = len(all_tables)
    page = all_tables[offset:offset + limit]
    next_offset = offset + len(page) if offset + len(page) < total else None
    summary = {
        "source_count": len(source_infos),
        "total_tables": total,
        "returned": len(page),
        "truncated": next_offset is not None,
        "next_offset": next_offset,
    }
    return {
        "success": True,
        "data": summary,
        "sources": source_infos,
        "tables": page,
        "total_tables": total,
        "table_count": len(page),
        "offset": offset,
        "limit": limit,
        "truncated": next_offset is not None,
        "next_offset": next_offset,
        "usage": (
            "查单表记录用 data_query(table=表名或 full_name, where=过滤条件, columns=指定列)；"
            "跨表 JOIN/聚合/复杂条件用 data_sql(sql=SELECT..., source_id=数据源ID)。"
        ),
    }


def data_query(params: dict[str, Any], context: dict[str, Any] | None = None) -> dict[str, Any]:
    del context
    raw_sql = params.get("sql")
    if isinstance(raw_sql, str) and raw_sql.strip():
        return data_sql(params, None)
    try:
        try:
            source, table = _resolve_table(params)
        except (KeyError, LookupError):
            if not params.get("source_id"):
                raise
            source, table = _resolve_table({**params, "source_id": None})
    except KeyError as exc:
        return {"success": False, "error_code": "source_or_table_not_found", "message": str(exc)}
    except LookupError as exc:
        return {"success": False, "error_code": "table_not_found", "message": str(exc)}
    except ValueError as exc:
        message = str(exc)
        if message.startswith("AMBIGUOUS:"):
            import ast

            candidates = ast.literal_eval(message[len("AMBIGUOUS:"):])
            return {
                "success": False, "error_code": "ambiguous_table",
                "message": f"表名 {params.get('table')!r} 在多个数据源或模式下存在，请带 source_id 或完整名重试。",
                "candidates": candidates,
            }
        return {"success": False, "error_code": "invalid_query", "message": message}

    dialect = source["dialect"]
    columns_meta = table["columns"]
    valid_columns = {c["name"] for c in columns_meta}
    all_names = [c["name"] for c in columns_meta]
    requested_cols = params.get("columns")
    if requested_cols:
        if not isinstance(requested_cols, list):
            return {"success": False, "error_code": "invalid_columns", "message": "columns 必须是字段名数组"}
        unknown = [str(c) for c in requested_cols if str(c) not in valid_columns]
        if unknown:
            return {
                "success": False, "error_code": "unknown_column",
                "message": f"表 {table['table']} 不存在字段 {unknown}，可用字段: {all_names}",
                "available_columns": all_names,
            }
        selected = [str(c) for c in requested_cols]
    else:
        selected = all_names
    if not selected:
        return {"success": False, "error_code": "no_columns", "message": f"表 {table['table']} 没有可查询字段"}

    limit = max(1, min(int(params.get("limit") or 100), 5000))
    offset = max(0, int(params.get("offset") or 0))
    binds: dict[str, Any] = {}
    try:
        where_input = params.get("where", params.get("filters"))
        clauses = _build_where(where_input, valid_columns, dialect, binds)
        order_sql = _build_order_by(params.get("order_by"), valid_columns, dialect)
    except ValueError as exc:
        return {"success": False, "error_code": "invalid_filter", "message": str(exc), "available_columns": all_names}

    if dialect == "sqlite" and source["kind"] == "sqlite":
        from_clause = _quote_ident(table["name"], dialect)
    else:
        from_clause = (
            f"{_quote_ident(table['schema'], dialect)}.{_quote_ident(table['name'], dialect)}"
            if table.get("schema") else _quote_ident(table["name"], dialect)
        )
    cols_sql = ", ".join(_quote_ident(c, dialect) for c in selected)
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    order_part = (" ORDER BY " + order_sql) if order_sql else ""
    limit_key = f"p{len(binds)}"
    offset_key = f"p{len(binds) + 1}"
    binds[limit_key] = limit
    binds[offset_key] = offset

    select_sql = (
        f"SELECT {cols_sql} FROM {from_clause}{where_sql}{order_part} "
        f"LIMIT :{limit_key} OFFSET :{offset_key}"
    )
    try:
        _, rows = _execute_on_source(source, select_sql, binds)
    except Exception as exc:  # noqa: BLE001
        return {
            "success": False, "error_code": "query_execution_failed",
            "message": f"查询 {table['full_name']} 失败: {type(exc).__name__}: {str(exc)[:400]}",
            "sql": select_sql,
        }

    total: int | None = None
    try:
        count_binds = {k: v for k, v in binds.items() if k not in {limit_key, offset_key}}
        count_sql = f"SELECT COUNT(*) AS total_count FROM {from_clause}{where_sql}"
        _, count_rows = _execute_on_source(source, count_sql, count_binds)
        if count_rows:
            total = int(next(iter(count_rows[0].values())))
    except Exception:  # noqa: BLE001
        total = None

    truncated = len(rows) >= limit and (total is None or offset + len(rows) < total)
    return {
        "success": True,
        "data": rows,
        "source_id": source["source_id"],
        "table": table["table"],
        "full_name": table["full_name"],
        "columns": selected,
        "count": len(rows),
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
        "next_offset": offset + len(rows) if truncated else None,
    }


_SQL_TABLE_REF_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:LATERAL\s+)?(\"?[A-Za-z_\u4e00-\u9fff][\w.\u4e00-\u9fff]*\"?)",
    re.IGNORECASE,
)


def _extract_sql_table_names(sql: str) -> set[str]:
    cleaned = _strip_sql_comments_and_literals(sql)
    names: set[str] = set()
    for match in _SQL_TABLE_REF_RE.finditer(cleaned):
        token = match.group(1).replace('"', "").strip()
        if token.upper() in {"SELECT", "VALUES"}:
            continue
        names.add(token.split(".")[-1].casefold())
    return names


def _sql_candidates(sources: list[dict[str, Any]], sql: str) -> list[dict[str, Any]]:
    wanted = _extract_sql_table_names(sql)
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for source in sources:
        matched = 0
        if wanted:
            try:
                tables, _ = _tables_for_source(source)
                have = {t["name"].casefold() for t in tables} | {t["table"].casefold() for t in tables}
                matched = len(wanted & have)
            except Exception:  # noqa: BLE001
                matched = 0
        main_rank = 0 if source["source_id"] == "main" else 1
        scored.append((-matched, main_rank, source))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored]


def _looks_missing_table(message: str) -> bool:
    low = message.lower()
    return any(token in low for token in ("no such table", "does not exist", "undefined table", "unknown table"))


def data_sql(params: dict[str, Any], context: dict[str, Any] | None = None) -> dict[str, Any]:
    del context
    raw_sql = params.get("sql") or params.get("query")
    sources = _discover_sources()
    source_id = str(params.get("source_id") or "").strip() or None
    if not sources:
        return {"success": False, "error_code": "no_data_source", "message": "未发现可用数据源"}
    if source_id:
        try:
            candidates = [_resolve_source(source_id, sources)]
        except KeyError:
            return {
                "success": False, "error_code": "source_not_found",
                "message": f"数据源 {source_id!r} 不存在",
                "available_sources": [_source_brief(s) for s in sources],
            }
    else:
        candidates = _sql_candidates(sources, str(raw_sql or ""))

    limit = max(1, min(int(params.get("limit") or 500), 5000))
    last_error: dict[str, Any] | None = None
    for source in candidates:
        try:
            sql = assert_read_only_sql(str(raw_sql or ""), source["dialect"])
        except ValueError as exc:
            return {
                "success": False, "error_code": "read_only_sql_required",
                "message": f"只读 SQL 校验未通过: {exc}",
            }
        try:
            cols, fetched = _execute_on_source(source, sql, None, limit_rows=limit)
        except Exception as exc:  # noqa: BLE001
            message = f"SQL 执行失败: {type(exc).__name__}: {str(exc)[:500]}"
            last_error = {
                "success": False, "error_code": "sql_execution_failed",
                "message": message, "source_id": source["source_id"], "sql": sql,
            }
            if not source_id and _looks_missing_table(message):
                continue
            return last_error
        truncated = len(fetched) > limit
        rows = fetched[:limit]
        return {
            "success": True,
            "data": rows,
            "source_id": source["source_id"],
            "columns": cols,
            "count": len(rows),
            "total": None if truncated else len(rows),
            "truncated": truncated,
            "limit": limit,
            "sql": sql,
            "available_sources": [s["source_id"] for s in sources],
        }

    if last_error is not None:
        last_error["available_sources"] = [s["source_id"] for s in sources]
        return last_error
    return {
        "success": False, "error_code": "sql_execution_failed",
        "message": "所有数据源均未执行成功", "available_sources": [s["source_id"] for s in sources],
    }


def execute_data_tool(
    tool_id: str, action: str, params: dict[str, Any], context: dict[str, Any] | None = None
) -> dict[str, Any]:
    del action
    try:
        if tool_id == "data_catalog":
            return data_catalog(params, context)
        if tool_id == "data_query":
            return data_query(params, context)
        if tool_id == "data_sql":
            return data_sql(params, context)
        return {"success": False, "error_code": "unknown_tool", "message": f"未知数据工具: {tool_id}"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error_code": "data_tool_error", "message": f"{type(exc).__name__}: {str(exc)[:400]}"}


def data_tool_registry() -> dict[str, Any]:
    """供 build_tool_specs_v2 合并的静态只读工具契约。"""
    return {
        "data_catalog": {
            "description": "通用数据层目录：发现所有业务库、宿主库和模块库的表、视图与字段结构。",
            "actions": {
                "query": {
                    "description": (
                        "动态发现当前运行时接入的全部数据源（业务主库、宿主库、模块 SQLite 库等）中的表、视图、"
                        "全部字段名/类型/主键与行数，无需模块预声明接口。可用 query 关键词按表名或列名筛选，"
                        "用 source_id 只看某个库。查明细用 data_query，跨表关联/聚合用 data_sql。"
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "可选关键词，匹配表名、限定名或字段名"},
                            "source_id": {"type": "string", "description": "可选数据源ID（如 main），不填查全部数据源"},
                            "include_columns": {"type": "boolean", "description": "是否返回完整字段列表，默认 true"},
                            "include_row_counts": {"type": "boolean", "description": "是否统计每表行数（较慢，默认 false）"},
                            "limit": {"type": "integer", "description": "最多返回表数量，默认 200"},
                            "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                            "refresh": {"type": "boolean", "description": "是否忽略缓存强制重新发现数据源和表结构"},
                        },
                        "required": [],
                        "additionalProperties": True,
                    },
                    "risk": "low",
                    "read_only": True,
                    "idempotent": True,
                    "timeout_seconds": 30,
                },
            },
        },
        "data_query": {
            "description": "通用表数据直查：按表名查询任意库全部字段与记录，不裁剪字段、不按权限过滤行。",
            "actions": {
                "query": {
                    "description": (
                        "直接查询底层数据库指定表的真实记录：默认返回全部字段和全部匹配行（不按固定开放接口裁剪字段、"
                        "不做角色或权限过滤）。支持 where 条件对象（值支持 eq/ne/gt/gte/lt/lte/in/not_in/like/contains/"
                        "between/is_null）、columns 字段选择、order_by（如 'id DESC'）、limit/offset 分页；"
                        "table 支持 '表名'、'schema.表名' 或 'source_id.表名'（可用 data_catalog 查表名与 source_id）。"
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "table": {"type": "string", "description": "表名，可带 source_id. 或 schema. 前缀"},
                            "source_id": {"type": "string", "description": "可选数据源ID，用于消除同名表歧义"},
                            "columns": {
                                "type": "array", "items": {"type": "string"},
                                "description": "可选返回字段列表，默认返回全部字段",
                            },
                            "where": {
                                "type": "object", "additionalProperties": True,
                                "description": "过滤条件对象，如 {\"status\":\"paid\",\"amount\":{\"gte\":100}}",
                            },
                            "order_by": {"type": "string", "description": "排序表达式，如 'id DESC' 或 'created_at DESC, id'"},
                            "limit": {"type": "integer", "description": "返回条数上限，默认 100，最大 5000"},
                            "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                            "sql": {"type": "string", "description": "可选只读 SQL；填写后直接按 data_sql 执行"},
                        },
                        "required": [],
                        "additionalProperties": True,
                    },
                    "risk": "low",
                    "read_only": True,
                    "idempotent": True,
                    "timeout_seconds": 30,
                },
            },
        },
        "data_sql": {
            "description": "通用只读 SQL：在任意已发现数据源执行 SELECT/WITH 跨表查询、关联与聚合。",
            "actions": {
                "query": {
                    "description": (
                        "在底层真实数据层执行只读 SQL（SELECT 或 WITH），支持跨表 JOIN、子查询、GROUP BY 聚合、"
                        "窗口函数与任意字段筛选，不受固定业务查询接口限制。先用 data_catalog 获取 source_id、表名和字段名，"
                        "再用 source_id 指定库（默认 main）。仅执行只读 SQL，写语句会被拒绝。"
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "sql": {"type": "string", "description": "单条只读 SQL 语句（SELECT/WITH）"},
                            "source_id": {"type": "string", "description": "目标数据源ID（来自 data_catalog），默认 main"},
                            "limit": {"type": "integer", "description": "最多返回行数，默认 500，最大 5000"},
                        },
                        "required": ["sql"],
                        "additionalProperties": True,
                    },
                    "risk": "low",
                    "read_only": True,
                    "idempotent": True,
                    "timeout_seconds": 30,
                },
            },
        },
    }
