"""Compatibility retrieval reads the confirmed authority, never legacy raw facts."""

from __future__ import annotations

import logging
from datetime import datetime
from operator import itemgetter
from typing import Any

from xcagi_core import exact_matches, rank_recall, relation_score

from app.application.ai_feature_isolation import (
    allows_channel,
    allows_memory_source,
    current_ai_feature_channel,
    memory_channel,
)
from app.application.user_memory.relation_retrieval import (
    memory_bytes,
    relation_paths,
    select_effective_records,
)
from app.application.user_memory.write import MemoryFactsStore
from app.domain.user_memory.policy import (
    is_erp_bound_memory,
    is_scoped_memory_owner,
    memory_statement,
)

logger = logging.getLogger(__name__)
CONTEXT_HEADER = "【相关记忆】"


def identifier_window(text: str) -> bytes:
    # 8000 original code points, plus two for the identifier boundary.
    return memory_bytes(text[:8002])


def score_memory(query: str, record: dict[str, Any], now: datetime | str | None = None) -> float:
    text = str(record.get("text") or memory_statement(record))
    ranked = rank_recall(memory_bytes(query.casefold()), [(memory_bytes(text.casefold()), 0, None)])
    return ranked[0][0] if ranked else 0.0


def search(
    query: str,
    *,
    scope: str,
    owner_id: str,
    limit: int = 5,
    min_score: float = 0.05,
    now: datetime | str | None = None,
    store: MemoryFactsStore | None = None,
) -> list[dict[str, Any]]:
    owner = str(owner_id or "").strip()
    if not is_scoped_memory_owner(owner):
        return []
    from app.domain.shared_services.user_memory_service import get_user_memory_service

    authority = get_user_memory_service()
    if store is not None and store is not authority._store:
        return []
    ranked = _recall(owner, query, authority, direct=True, relations=False)
    return [
        {
            "id": hit["metadata"]["source_memory_id"],
            "text": hit["content"],
            "score": hit["score"],
            "revision": hit["metadata"]["source_revision"],
            "updated_at": hit["updated_at"],
        }
        for hit in ranked
        if hit["score"] >= float(min_score)
    ][: max(0, int(limit))]


def build_memory_context(
    query: str,
    *,
    scope: str,
    owner_id: str,
    limit: int = 5,
    max_chars: int = 800,
    now: datetime | str | None = None,
    store: MemoryFactsStore | None = None,
) -> str:
    hits = search(query, scope=scope, owner_id=owner_id, limit=limit, now=now, store=store)
    if not hits or max_chars <= 0:
        return ""
    lines = [CONTEXT_HEADER]
    lines.extend(f"{index}. {hit['text']}" for index, hit in enumerate(hits, start=1))
    return "\n".join(lines)[:max_chars]


def _eligible(authority: Any, owner: str) -> list[dict[str, Any]]:
    raw = authority.list_memories(owner, status="active")
    if not isinstance(raw, list):
        return []
    active, _, _ = select_effective_records(raw)
    return [row for row in active if not is_erp_bound_memory(row)]


def filter_recalled_memories(
    user_id: str,
    hits: list[dict[str, Any]],
    *,
    memory_service: Any = None,
    capture_eligible: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Indexes propose matches; only the current authority revision supplies facts.

    Legacy raw turns and indexes without provenance are intentionally not adopted.
    This also fences stale replicas when deletion, correction or indexing fails.
    """
    if not is_scoped_memory_owner(user_id) or not hits:
        return []
    if memory_service is None:
        from app.domain.shared_services.user_memory_service import get_user_memory_service

        memory_service = get_user_memory_service()
    current = {str(r.get("memory_id") or ""): r for r in _eligible(memory_service, user_id)}
    if capture_eligible is not None:
        capture_eligible.extend(current.values())
    # Preserve the original lexical budget. Recheck every fact and path step
    # against its current authority, even for replicas predating channel tags.
    channel = current_ai_feature_channel()
    current = {
        key: row for key, row in current.items() if allows_memory_source(row, user_id, channel)
    }
    accepted: list[dict[str, Any]] = []
    for hit in hits:
        metadata = hit.get("metadata") if isinstance(hit, dict) else None
        if not isinstance(metadata, dict) or metadata.get("source_owner_id") != user_id:
            continue
        source_id = str(metadata.get("source_memory_id") or "")
        record = current.get(source_id)
        if record is None or not allows_channel(metadata, channel):
            continue
        revision = metadata.get("source_revision")
        if type(revision) is not int:
            continue
        if revision <= 0 or revision != int(record.get("revision") or 1):
            continue
        path = metadata.get("relation_path")
        checked_path: list[dict[str, Any]] = []
        if path:
            if not isinstance(path, list) or len(path) > 3:
                continue
            for step in path:
                if not isinstance(step, dict):
                    break
                step_id = str(step.get("memory_id") or "")
                previous = current.get(step_id)
                if (
                    previous is None
                    or step.get("scope") != "owner"
                    or type(step.get("revision")) is not int
                    or step.get("revision") != previous.get("revision")
                ):
                    break
                checked_path.append({**step, "statement": memory_statement(previous)})
            if len(checked_path) != len(path) or checked_path[-1]["memory_id"] != source_id:
                continue
        text = memory_statement(record)
        accepted.append(
            {
                **hit,
                "content": text,
                "memory": text,
                "text": text,
                "metadata": {
                    **metadata,
                    "status": "active",
                    "eligible_for_planner": True,
                    "source_policy": record.get("source_policy"),
                    **({"relation_path": checked_path} if checked_path else {}),
                },
            }
        )
    return accepted


def recall_authoritative_memories(
    user_id: str, query: str, limit: int = 5, *, min_score: float = 0.0
) -> list[dict[str, Any]]:
    """Direct and graph candidates share a snapshot and a final authority recheck."""
    hits = _recall(user_id, query, direct=True)
    direct, related = [], []
    for hit in hits:
        (related if hit["metadata"].get("relation_path") else direct).append(hit)
    return merge_relation_hits(direct, related, limit=limit, min_score=min_score)


def recall_scoped_memories(user_id: str, query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Recall through the existing governed RAG service, not a surface-owned index.

    The caller must resolve the authorized owner before invoking this function.
    The authority fallback is also used when the projection cannot initialize.
    """
    from app.application.user_memory_vector_app_service import get_user_memory_rag_app_service
    from app.utils.deployment import env_float
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    if not is_scoped_memory_owner(user_id) or not str(query or "").strip():
        return []
    bounded = max(1, min(20, int(limit)))
    try:
        result = get_user_memory_rag_app_service().query(
            user_id=user_id, query_text=query, top_k=bounded
        )
        hits = (result.get("hits") or []) if result.get("success") else []
    except PermissionError:
        raise
    except RECOVERABLE_ERRORS:
        logger.warning("Memory projection unavailable; using the original authority", exc_info=True)
        hits = recall_authoritative_memories(
            user_id, query, bounded, min_score=env_float("XCAGI_MEMORY_RAG_MIN_SCORE", 0.0)
        )
    channel = current_ai_feature_channel()
    hits = filter_recalled_memories(user_id, hits)
    return [hit for hit in hits if allows_channel(hit.get("metadata"), channel)][:bounded]


def relation_recall_hits(
    user_id: str, query: str, *, memory_service: Any = None
) -> list[dict[str, Any]]:
    return _recall(user_id, query, memory_service)


def _recall(
    user_id: str,
    query: str,
    memory_service: Any = None,
    *,
    direct: bool = False,
    relations: bool = True,
    identifiers: set[str] | None = None,
    lexical_budget: int = 0,
    excluded: set[str] | None = None,
    eligible_snapshot: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not is_scoped_memory_owner(user_id):
        return []
    if memory_service is None:
        from app.domain.shared_services.user_memory_service import get_user_memory_service

        memory_service = get_user_memory_service()
    if eligible_snapshot is None:
        eligible_snapshot = _eligible(memory_service, user_id)
    rows = [{**r, "scope": "owner", "statement": memory_statement(r)} for r in eligible_snapshot]
    hits: list[dict[str, Any]] = []

    def add(row, score, *, path=None, mode=None):
        mid = str(row.get("memory_id") or "")
        metadata: dict[str, Any] = {
            "source": "memory_v2_relation" if path else "memory_v2",
            "source_memory_id": mid if path else row["memory_id"],
            "source_revision": int(row.get("revision") or 1),
            "source_owner_id": user_id,
        }
        hit = {"score": score, "chunk_id": mid, "metadata": metadata}
        if path:
            metadata["relation_path"] = path
        else:
            metadata["ai_feature_channel"] = memory_channel(row)
            hit["updated_at"] = str(row.get("updated_at") or "")
        if mode:
            metadata["retrieval_mode"] = mode
        hits.append(hit)

    if direct:
        inputs = [(memory_bytes(row["statement"].casefold()), 0, None) for row in rows]
        for score, i in rank_recall(memory_bytes(query.casefold()), inputs):
            add(rows[i], score)
    if relations:
        channel = current_ai_feature_channel()
        allowed = [row for row in rows if allows_memory_source(row, user_id, channel)]
        paths, _ = relation_paths(query, allowed, max_hops=2)
        for row in rows:
            path = paths.get(("owner", str(row.get("memory_id") or "")), [])
            if len(path) >= 2:
                add(row, round(relation_score(len(path)), 6), path=path, mode="relation")
    if identifiers:
        window = [
            row for row in rows[:lexical_budget] if not excluded or row.get("memory_id") not in excluded
        ]
        for i in exact_matches(identifiers, [identifier_window(row["statement"]) for row in window]):
            add(window[i], 1.0, mode="lexical_exact")
    # Read again after scoring. Only this revision may supply content and path evidence.
    return filter_recalled_memories(user_id, hits, memory_service=memory_service)


def fill_governed_hits(
    user_id: str,
    query: str,
    hits: list[dict[str, Any]],
    *,
    limit: int,
    min_score: float,
    lexical_budget: int,
    channel: str | None,
    excluded: set[str],
    identifiers: set[str],
    eligible_snapshot: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if identifiers and len(hits) < limit and is_scoped_memory_owner(user_id):
        supplements = _recall(
            user_id,
            query,
            identifiers=identifiers,
            lexical_budget=lexical_budget,
            excluded=excluded,
            eligible_snapshot=eligible_snapshot,
        )
    else:
        supplements = relation_recall_hits(user_id, query)
    relations, exact = [], []
    for hit in supplements:
        metadata = hit["metadata"]
        if not allows_channel(metadata, channel):
            continue
        if metadata.get("retrieval_mode") == "lexical_exact":
            if hit["score"] >= min_score:
                exact.append(hit)
        else:
            relations.append(hit)
    result = merge_relation_hits(hits, relations, limit=limit, min_score=min_score)
    if not exact or len(result) >= limit:
        return result

    identity = itemgetter("source_owner_id", "source_memory_id", "source_revision")
    seen = {identity(hit["metadata"]) for hit in result}
    for hit in exact:
        if len(result) >= limit:
            break
        key = identity(hit["metadata"])
        if key not in seen:
            result.append(hit)
            seen.add(key)
    return result


def merge_relation_hits(
    direct: list[dict[str, Any]],
    related: list[dict[str, Any]],
    *,
    limit: int,
    min_score: float = 0.0,
) -> list[dict[str, Any]]:
    if min_score > 0:
        direct = [hit for hit in direct if float(hit.get("score") or 0.0) >= min_score]
        related = [hit for hit in related if float(hit.get("score") or 0.0) >= min_score]
    bounded = max(1, min(20, int(limit)))
    seen = {
        str((hit.get("metadata") or {}).get("source_memory_id") or hit.get("chunk_id") or "")
        for hit in direct
    }
    extra = [
        hit
        for hit in sorted(related, key=lambda item: -float(item.get("score") or 0.0))
        if str(hit["metadata"]["source_memory_id"]) not in seen
    ]
    if not extra or bounded == 1:
        return (direct or extra)[:bounded]
    # Reserve at most one graph-only slot rather than pretending its score is vector cosine.
    primary = direct[: bounded - 1]
    return [*primary, *extra[: bounded - len(primary)]]


def format_relation_evidence(hit: dict[str, Any]) -> str:
    metadata = hit.get("metadata")
    path = metadata.get("relation_path") if isinstance(metadata, dict) else None
    if not isinstance(path, list) or len(path) < 2:
        return ""
    evidence = "；".join(
        str(step.get("statement") or "").replace("\\n", " ")[:120]
        for step in path[:3]
        if isinstance(step, dict)
    )
    return f"（关联记录，仅供参考，不能证明身份或传递关系：{evidence}）" if evidence else ""
