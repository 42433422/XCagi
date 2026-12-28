"""MemoryV2 召回重排。保留来源 ID 和版本，不在此处确认事实。"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from xcagi_core import MemoryQuery


def utc_now() -> datetime:
    return datetime.now(UTC)


def today_iso(now: datetime | None = None) -> str:
    return (now or utc_now()).date().isoformat()


def iso_at(now: datetime | None = None) -> str:
    return (now or utc_now()).isoformat(timespec="seconds")


def expiration_iso(days: int, *, now: datetime | None = None) -> str:
    base = (now or utc_now()).date()
    return (base + timedelta(days=max(1, int(days)))).isoformat()


def normalize_value(value: Any) -> str:
    """归一化值用于 NOOP 判定：去空白、去标点、数字统一。"""
    text = str(value or "").strip().lower()
    return re.sub(r"[\s，。；、,;:：\"'“”‘’]", "", text)


def is_active(metadata: dict[str, Any] | None, *, now: datetime | None = None) -> bool:
    """有效记忆：未被替代、未过 valid_to、未过 expiration_date、已生效。"""
    meta = metadata if isinstance(metadata, dict) else {}
    if str(meta.get("superseded_by") or "").strip():
        return False
    today = today_iso(now)
    valid_to = str(meta.get("valid_to") or "").strip()
    if valid_to and valid_to[:10] <= today:
        return False
    expiration = str(meta.get("expiration_date") or "").strip()
    if expiration and expiration[:10] < today:
        return False
    return str(meta.get("valid_from") or "").strip()[:10] <= today


def lexical_overlap(query: str, content: str) -> float:
    """Compute the same sparse overlap as the batch memory ranker."""
    return MemoryQuery(str(query or "")).overlap(str(content or ""))


def _age_seconds(meta: dict[str, Any], now: datetime | None) -> float:
    raw = str(meta.get("valid_from") or meta.get("created_at") or "").strip()
    if not raw:
        return 0.0
    try:
        created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return ((now or utc_now()) - created).total_seconds()


def rank_hits(
    hits: list[dict[str, Any]],
    *,
    query: str,
    limit: int = 3,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """过滤失效记忆后，按向量 + 词法 + 类型 + 时效重排。"""
    tokens = MemoryQuery(str(query or ""))
    rows = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        metadata = hit.get("metadata")
        meta = metadata if isinstance(metadata, dict) else {}
        if not is_active(meta, now=now):
            continue
        content, vector = str(hit.get("content") or ""), float(hit.get("score") or 0.0)
        fact = str(meta.get("memory_type") or "utterance") == "fact"
        age = 0.0 if fact else _age_seconds(meta, now)
        # UTF-8 byte order matches Python code points, including unpaired surrogates.
        key = str(hit.get("chunk_id") or "").encode("utf-8", "surrogatepass")
        rows.append((hit, content, vector, fact, age, key))
    take = min(len(rows), max(1, int(limit)))
    return [
        {**hit, "score": score, "retrieval": {
            "vector": round(vector, 6), "lexical": round(lexical, 6), "recency": round(recency, 6),
        }}
        for hit, score, vector, lexical, recency in tokens.rank(rows, take)
    ]


__all__ = [
    "expiration_iso", "is_active", "iso_at", "lexical_overlap",
    "normalize_value", "rank_hits", "today_iso", "utc_now",
]
