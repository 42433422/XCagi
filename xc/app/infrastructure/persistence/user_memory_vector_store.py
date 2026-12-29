from __future__ import annotations

import json
import logging
import os
import time
from abc import abstractmethod
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.domain.excel.ports import VectorStorePort
from app.infrastructure.persistence.sqlite_vector_store import rank_sqlite_vector_rows
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.path_io.external_sqlite import connect_sqlite
from app.utils.path_io.path_utils import get_app_data_dir

logger = logging.getLogger(__name__)


_USER_MEMORY_VECTOR_DIM = 256


_Execute = Callable[[str, dict[str, Any]], Any]
_COUNT = "SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = :index_id"
_REFRESH = f"UPDATE user_memory_vector_indexes SET chunk_count = ({_COUNT})"
_TOUCH = _REFRESH + ", updated_at = :updated_at WHERE index_id = :index_id"


def _chunk_upsert(values: str, revision: str, integer: str) -> str:
    # Compile the two dialects once, with only static SQL fragments. The owner
    # and immutable revision checks must run atomically inside ON CONFLICT.
    current = revision.format(column="user_memory_vector_chunks.metadata")
    incoming = revision.format(column="EXCLUDED.metadata")
    old = f"COALESCE(CAST({current} AS {integer}), 0)"
    new = f"COALESCE(CAST({incoming} AS {integer}), 0)"
    return f"""
        INSERT INTO user_memory_vector_chunks(chunk_id, index_id, content, embedding, metadata, created_at)
        VALUES(:chunk_id, :index_id, :content, {values}, :created_at)
        ON CONFLICT(chunk_id) DO UPDATE SET
            content = EXCLUDED.content,
            embedding = EXCLUDED.embedding,
            metadata = EXCLUDED.metadata,
            created_at = EXCLUDED.created_at,
            index_id = EXCLUDED.index_id
        WHERE user_memory_vector_chunks.index_id = EXCLUDED.index_id
          AND {old} <= {new}
          AND ({old} < {new} OR user_memory_vector_chunks.content = EXCLUDED.content
               OR ({current} IS NULL AND {incoming} IS NULL))
    """


def _query_filters(filters: dict[str, Any] | None) -> tuple[float | None, bool]:
    query = filters if isinstance(filters, dict) else {}
    try:
        raw = query.get("created_after")
        after = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        after = None
    return after, bool(query.get("governed_only"))


class _MemoryVectorStore(VectorStorePort):
    """Share index ownership, retention and cache rules. Drivers supply SQL dialect and transaction."""

    _upsert: str
    _source_id: str
    _owner_id: str
    _offset: str

    @abstractmethod
    def _transaction(self, *, write: bool = False) -> AbstractContextManager[_Execute]: ...

    @staticmethod
    def _decode_metadata(value: Any) -> Any:
        return value

    def create_or_update_index(self, index_id: str, user_id: str) -> None:
        now = time.time()
        with self._transaction(write=True) as execute:
            execute(
                """
                INSERT INTO user_memory_vector_indexes(index_id, user_id, created_at, updated_at, chunk_count)
                VALUES(:index_id, :user_id, :created_at, :updated_at, 0)
                ON CONFLICT(index_id) DO UPDATE SET
                    user_id = EXCLUDED.user_id, updated_at = EXCLUDED.updated_at
                """,
                {"index_id": index_id, "user_id": user_id, "created_at": now, "updated_at": now},
            )

    def upsert_chunks(self, index_id: str, chunks: list[dict[str, Any]]) -> int:
        if not chunks:
            return 0
        now = time.time()
        written = 0
        with self._transaction(write=True) as execute:
            for chunk in chunks:
                inserted = execute(
                    self._upsert,
                    {
                        "chunk_id": str(chunk["chunk_id"]),
                        "index_id": index_id,
                        "content": str(chunk["content"]),
                        "embedding": json.dumps(chunk["embedding"], ensure_ascii=False),
                        "metadata": json.dumps(chunk.get("metadata", {}), ensure_ascii=False),
                        "created_at": now,
                    },
                )
                written += max(0, int(inserted.rowcount or 0))
            execute(_TOUCH, {"index_id": index_id, "updated_at": now})
        return written

    def semantic_snapshot(
        self, index_id: str, fingerprint: str, cutoff: float, governed_only: bool, limit: int
    ) -> list[dict[str, Any]]:
        governed = (
            f" AND {self._owner_id} = :owner AND {self._source_id} IS NOT NULL"
            if governed_only
            else ""
        )
        with self._transaction() as execute:
            rows = execute(
                "SELECT c.chunk_id, c.content, c.metadata, s.content_sha, s.embedding "
                "FROM user_memory_vector_chunks c LEFT JOIN user_memory_semantic_vectors s "
                "ON s.chunk_id = c.chunk_id AND s.fingerprint = :fingerprint "
                "WHERE c.index_id = :owner AND c.created_at >= :cutoff"
                + governed
                + " ORDER BY c.created_at DESC, c.chunk_id DESC LIMIT :limit",
                {"owner": index_id, "fingerprint": fingerprint, "cutoff": cutoff, "limit": limit},
            ).fetchall()
        return [
            {
                "chunk_id": chunk_id,
                "content": content,
                "metadata": self._decode_metadata(metadata),
                "content_sha": sha,
                "embedding": embedding,
            }
            for chunk_id, content, metadata, sha, embedding in rows
        ]

    @staticmethod
    def _cache_values(row: dict[str, Any]) -> dict[str, Any]:
        return row

    def cache_semantic_vectors(
        self, index_id: str, fingerprint: str, rows: list[dict[str, Any]]
    ) -> None:
        with self._transaction(write=True) as execute:
            for row in rows:
                execute(
                    "INSERT INTO user_memory_semantic_vectors "
                    "(chunk_id, fingerprint, content_sha, embedding) "
                    "SELECT chunk_id, :fingerprint, :content_sha, :embedding "
                    "FROM user_memory_vector_chunks "
                    "WHERE index_id = :owner AND chunk_id = :chunk_id AND content = :content "
                    "ON CONFLICT (chunk_id, fingerprint) DO UPDATE SET "
                    "content_sha = EXCLUDED.content_sha, embedding = EXCLUDED.embedding",
                    {**self._cache_values(row), "owner": index_id, "fingerprint": fingerprint},
                )

    def prune_index(self, *, index_id: str, older_than: float, max_chunks: int) -> int:
        """Physically expire old user memory and retain only the newest bounded set."""
        bounded = max(1, min(10000, int(max_chunks)))
        params = {"index_id": index_id}
        with self._transaction(write=True) as execute:
            before = execute(_COUNT, params).fetchone()[0]
            execute(
                "DELETE FROM user_memory_vector_chunks WHERE index_id = :index_id AND created_at < :older_than",
                {**params, "older_than": float(older_than)},
            )
            execute(
                "DELETE FROM user_memory_vector_chunks WHERE index_id = :index_id AND chunk_id IN ("
                "SELECT chunk_id FROM user_memory_vector_chunks WHERE index_id = :index_id "
                f"ORDER BY created_at DESC, chunk_id DESC {self._offset})",
                {**params, "max_chunks": bounded},
            )
            execute(_TOUCH, {**params, "updated_at": time.time()})
            after = execute(_COUNT, params).fetchone()[0]
        return max(0, int(before or 0) - int(after or 0))

    def list_indexes(self) -> list[dict[str, Any]]:
        with self._transaction() as execute:
            rows = execute(
                "SELECT index_id, user_id, created_at, updated_at, chunk_count "
                "FROM user_memory_vector_indexes ORDER BY updated_at DESC",
                {},
            ).fetchall()
        fields = ("index_id", "user_id", "created_at", "updated_at", "chunk_count")
        return [dict(zip(fields, row, strict=True)) for row in rows]

    def delete_source(self, *, index_id: str, source_memory_id: str) -> int:
        with self._transaction(write=True) as execute:
            result = execute(
                "DELETE FROM user_memory_vector_chunks WHERE index_id = :index_id "
                f"AND {self._source_id} = :source_id",
                {"index_id": index_id, "source_id": source_memory_id},
            )
            execute(_REFRESH + " WHERE index_id = :index_id", {"index_id": index_id})
        return max(0, int(result.rowcount or 0))

    def delete_index(self, index_id: str) -> bool:
        with self._transaction(write=True) as execute:
            result = execute(
                "DELETE FROM user_memory_vector_indexes WHERE index_id = :index_id",
                {"index_id": index_id},
            )
        return bool(getattr(result, "rowcount", 0) > 0)


class PgUserMemoryVectorStore(_MemoryVectorStore):
    """用户记忆向量存储（Postgres + pgvector）。

    表结构：
    - user_memory_vector_indexes
    - user_memory_vector_chunks
    """

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._ensure_tables()

    @property
    def _engine(self) -> Engine:
        # Resolve on use so an authoritative pool refresh cannot leave a stale borrower.
        from app.db import _get_engine_for_url

        return _get_engine_for_url(self._database_url)

    def _ensure_tables(self) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS user_memory_vector_indexes (
                        index_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL,
                        updated_at DOUBLE PRECISION NOT NULL,
                        chunk_count INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS user_memory_vector_chunks (
                        chunk_id TEXT PRIMARY KEY,
                        index_id TEXT NOT NULL REFERENCES user_memory_vector_indexes(index_id) ON DELETE CASCADE,
                        content TEXT NOT NULL,
                        embedding vector(256) NOT NULL,
                        metadata JSONB NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS user_memory_semantic_vectors (
                        chunk_id TEXT NOT NULL REFERENCES user_memory_vector_chunks(chunk_id) ON DELETE CASCADE,
                        fingerprint TEXT NOT NULL,
                        content_sha TEXT NOT NULL,
                        embedding TEXT NOT NULL,
                        PRIMARY KEY (chunk_id, fingerprint)
                    )"""
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_user_memory_vector_chunks_index_id ON user_memory_vector_chunks(index_id)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_user_memory_vector_chunks_embedding ON user_memory_vector_chunks USING ivfflat (embedding vector_cosine_ops)"
                )
            )

    _upsert = _chunk_upsert(
        "CAST(:embedding AS vector), CAST(:metadata AS jsonb)",
        "{column}->>'source_revision'",
        "BIGINT",
    )
    _source_id = "metadata->>'source_memory_id'"
    _owner_id = "metadata->>'source_owner_id'"
    _offset = "OFFSET :max_chunks"

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[_Execute]:
        with self._engine.begin() as conn:
            yield lambda sql, params: conn.execute(text(sql), params)

    def query(
        self,
        index_id: str,
        query_vector: list[float],
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        created_after, governed_only = _query_filters(filters)
        created_clause = " AND created_at >= :created_after" if created_after is not None else ""
        if governed_only:
            created_clause += " AND metadata->>'source_owner_id' = :index_id AND metadata->>'source_memory_id' IS NOT NULL"
        params = {
            "index_id": index_id,
            "query_vector": json.dumps(query_vector, ensure_ascii=False),
            "top_k": max(int(top_k), 1),
        }
        if created_after is not None:
            params["created_after"] = created_after
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    text(
                        f"""
                    SELECT
                        chunk_id,
                        content,
                        metadata,
                        1 - (embedding <=> CAST(:query_vector AS vector)) AS score
                    FROM user_memory_vector_chunks
                    WHERE index_id = :index_id{created_clause}
                    ORDER BY embedding <=> CAST(:query_vector AS vector)
                    LIMIT :top_k
                    """
                    ),
                    params,
                )
                .mappings()
                .all()
            )

        return [
            {
                "chunk_id": row["chunk_id"],
                "content": row["content"],
                "metadata": row["metadata"] or {},
                "score": float(row["score"] or 0.0),
            }
            for row in rows
        ]


class SQLiteUserMemoryVectorStore(_MemoryVectorStore):
    """用户记忆向量存储（SQLite + Python 相似度计算）。"""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._ensure_tables()

    @contextmanager
    def _get_conn(self):
        conn = connect_sqlite(self._db_path)
        # SQLite 默认不开启外键约束；不启用会导致 ON DELETE CASCADE 无效。
        try:
            conn.execute("PRAGMA foreign_keys = ON")
        except RECOVERABLE_ERRORS:
            pass
        conn.row_factory = None
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_tables(self) -> None:
        with self._get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_memory_vector_indexes (
                    index_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_memory_vector_chunks (
                    chunk_id TEXT PRIMARY KEY,
                    index_id TEXT NOT NULL REFERENCES user_memory_vector_indexes(index_id) ON DELETE CASCADE,
                    content TEXT NOT NULL,
                    embedding TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS user_memory_semantic_vectors (
                    chunk_id TEXT NOT NULL REFERENCES user_memory_vector_chunks(chunk_id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL,
                    content_sha TEXT NOT NULL,
                    embedding TEXT NOT NULL,
                    PRIMARY KEY (chunk_id, fingerprint)
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_memory_vector_chunks_index_id ON user_memory_vector_chunks(index_id)"
            )
            conn.commit()

    _upsert = _chunk_upsert(
        ":embedding, :metadata", "json_extract({column}, '$.source_revision')", "INTEGER"
    )
    _source_id = "json_extract(metadata, '$.source_memory_id')"
    _owner_id = "json_extract(metadata, '$.source_owner_id')"
    _offset = "LIMIT -1 OFFSET :max_chunks"

    @staticmethod
    def _cache_values(row: dict[str, Any]) -> dict[str, Any]:
        # SQLite callers expect KeyError before binding an incomplete cache row.
        return {k: row[k] for k in ("content_sha", "embedding", "chunk_id", "content")}

    @staticmethod
    def _decode_metadata(value: Any) -> Any:
        return json.loads(value)

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[_Execute]:
        with self._get_conn() as conn:
            yield conn.execute
            if write:
                conn.commit()

    def query(
        self,
        index_id: str,
        query_vector: list[float],
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        created_after, governed_only = _query_filters(filters)
        where = "index_id = ?"
        parameters: list[Any] = [index_id]
        if created_after is not None:
            where += " AND created_at >= ?"
            parameters.append(created_after)
        if governed_only:
            where += " AND json_extract(metadata, '$.source_owner_id') = ? AND json_extract(metadata, '$.source_memory_id') IS NOT NULL"
            parameters.append(index_id)
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT chunk_id, content, embedding, metadata FROM user_memory_vector_chunks WHERE "
                + where,
                parameters,
            ).fetchall()

        return rank_sqlite_vector_rows(rows, query_vector, int(top_k))


_user_memory_sqlite_vector_store_instance: SQLiteUserMemoryVectorStore | None = None
_user_memory_pg_vector_store_instance: PgUserMemoryVectorStore | None = None
_user_memory_pg_bound_url: str | None = None
_user_memory_vector_store_instance: VectorStorePort | None = None


def _clear_user_memory_vector_app_singletons() -> None:
    try:
        import app.application.user_memory_vector_app_service as um

        um._user_memory_vector_ingest_service = None
        um._user_memory_rag_service = None
    except RECOVERABLE_ERRORS:
        logger.debug("clear user_memory_vector_app_service singletons skipped", exc_info=True)


def _default_user_memory_vector_db_path() -> str:
    env_path = os.environ.get("USER_MEMORY_VECTOR_DB_PATH", "").strip()
    if env_path:
        folder = os.path.dirname(env_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        return env_path
    folder = os.path.join(get_app_data_dir(), "vectors")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "user_memory_vectors.db")


def get_user_memory_sqlite_vector_store() -> SQLiteUserMemoryVectorStore:
    global _user_memory_sqlite_vector_store_instance
    if _user_memory_sqlite_vector_store_instance is None:
        _user_memory_sqlite_vector_store_instance = SQLiteUserMemoryVectorStore(
            db_path=_default_user_memory_vector_db_path()
        )
    return _user_memory_sqlite_vector_store_instance


def get_user_memory_pg_vector_store() -> PgUserMemoryVectorStore:
    """与主库 / Excel 向量一致：对 VECTOR_DB_URL 应用当前请求的 Mod 选库规则。"""
    global _user_memory_pg_vector_store_instance, _user_memory_pg_bound_url
    from app.db import database_url_for_active_extension

    base = (os.environ.get("VECTOR_DB_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if not base:
        raise ValueError("缺少 VECTOR_DB_URL / DATABASE_URL 配置")
    want = database_url_for_active_extension(base)
    if _user_memory_pg_vector_store_instance is None or (_user_memory_pg_bound_url or "") != want:
        if _user_memory_pg_vector_store_instance is not None:
            # The old store only borrowed its pool; other consumers may still use it.
            _clear_user_memory_vector_app_singletons()
        _user_memory_pg_vector_store_instance = PgUserMemoryVectorStore(database_url=want)
        _user_memory_pg_bound_url = want
    return _user_memory_pg_vector_store_instance


def get_user_memory_vector_store() -> VectorStorePort:
    """获取用户记忆向量存储实例（带 SQLite fallback）。"""

    global _user_memory_vector_store_instance
    use_sqlite_fallback = (
        os.environ.get("ENABLE_SQLITE_VECTOR_FALLBACK", "0") or "0"
    ).strip() == "1"
    if not use_sqlite_fallback:
        # 桌面端 DATABASE_URL 就是 SQLite；PG store 会在 SQLite 连接上执行
        # CREATE EXTENSION vector 直接语法报错。URL 为 sqlite 时自动降级，
        # 无需再依赖显式环境变量。
        base = (os.environ.get("VECTOR_DB_URL") or os.environ.get("DATABASE_URL") or "").strip()
        use_sqlite_fallback = base.lower().startswith("sqlite")
    if use_sqlite_fallback:
        if _user_memory_vector_store_instance is None:
            _user_memory_vector_store_instance = get_user_memory_sqlite_vector_store()
        return _user_memory_vector_store_instance
    return get_user_memory_pg_vector_store()
