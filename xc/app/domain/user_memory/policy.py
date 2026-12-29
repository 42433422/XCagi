"""Candidate source governance and stable normalization, independent of storage."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from xcagi_core import is_recallable_memory as is_recallable_memory
from xcagi_core import memory_position, memory_source_review

from app.domain.user_memory.records import UserMemory


@dataclass(frozen=True)
class PolicyPorts:
    types: Callable[[], Collection[str]]
    statuses: Callable[[], Collection[str]]
    blocked_sources: Callable[[], Collection[str]]
    trusted_sources: Callable[[], Collection[str]]
    observed_sources: Callable[[], Collection[str]]


class MemoryPolicy:
    def __init__(self, ports: PolicyPorts) -> None:
        self.ports = ports

    def normalize_type(self, memory_type: str) -> str:
        normalized = str(memory_type or "").strip().lower()
        aliases = {
            "pref": "preference",
            "preference_memory": "preference",
            "entity_memory": "entity",
            "episodic_memory": "episodic",
            "task": "episodic",
        }
        normalized = aliases.get(normalized, normalized)
        if normalized not in self.ports.types():
            raise ValueError(f"unsupported memory_type: {memory_type}")
        return normalized

    def normalize_status(self, status: str) -> str:
        normalized = str(status or "").strip().lower()
        if normalized not in self.ports.statuses():
            raise ValueError(f"unsupported memory status: {status}")
        return normalized

    def fingerprint(self, memory_type: str, key: str, value: Any) -> str:
        raw = json.dumps(
            {"memory_type": memory_type, "key": key, "value": value},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def govern_candidate(
        self, *, source: str, confidence: float, evidence: list[dict[str, Any]] | None
    ) -> dict[str, Any]:
        normalized = str(source or "agent_observation").strip().lower().replace(" ", "_")[:80]
        try:
            score: float | None = float(confidence)
        except (TypeError, ValueError):
            score = None
        items = [dict(item) for item in list(evidence or []) if isinstance(item, dict) and item]
        result: dict[str, Any] = memory_source_review(self.ports, normalized or "agent_observation", items[:10], score)
        return result

    def find_record(self, memory: UserMemory, memory_id: str) -> tuple[int, dict[str, Any] | None]:
        position: tuple[int, dict[str, Any] | None] = memory_position(
            memory.memory_v2_records, str(memory_id or ""), False
        )
        return position


def is_scoped_memory_owner(user_id: str) -> bool:
    return str(user_id or "").startswith(
        ("personal-memory:v1:", "enterprise-memory:v1:", "global-preference:v1:")
    )


def is_erp_bound_memory(record: Any) -> bool:
    """Claims tied to ERP must not enter unscoped vector or legacy recall."""
    if not isinstance(record, dict):
        return False
    if record.get("source") == "erp_authority":
        return True
    evidence = record.get("evidence")
    return isinstance(evidence, list) and any(
        isinstance(item, dict) and item.get("kind") == "erp_fact_reference_v1" for item in evidence
    )


def memory_statement(record: dict[str, Any]) -> str:
    value = record.get("value")
    if isinstance(value, dict) and value.get("statement"):
        return str(value["statement"])
    rendered = (
        value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    )
    return f"{record.get('key') or '记忆'}：{rendered}"
