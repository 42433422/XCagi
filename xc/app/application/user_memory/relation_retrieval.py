"""Bounded, read-only graph recall over the existing MemoryV2 authority.

A path is evidence of connected recorded assertions, not an inferred fact or
proof of entity identity. Names never bridge different owners/scopes. Only
typed, non-generic entities bridge records; literal attributes are terminals.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from math import ceil
from typing import Any

from xcagi_core import memory_records, relation_mentions, relation_walk

from app.domain.user_memory.policy import is_recallable_memory

_NAMED_TYPES = frozenset({"person", "organization", "project", "product", "place"})
_GENERIC = frozenset({"user", "self", "用户", "本人", "公司", "客户", "项目"})
RecordKey = tuple[str, str]


def record_key(row: dict[str, Any]) -> RecordKey:
    return str(row.get("scope") or ""), str(row.get("memory_id") or "")


def _roles(value: Any) -> list[dict[str, Any]]:
    entities = value.get("entities") if isinstance(value, dict) else None
    if not isinstance(entities, list):
        return []
    return [
        e for e in entities[:6]
        if isinstance(e, dict) and isinstance(e.get("role"), str) and e["role"] in ("subject", "object")
    ]


def memory_bytes(text: str) -> bytes:
    # Preserve code-point order and distinct legacy IDs, including unpaired surrogates.
    return text.encode("utf-8", "surrogatepass")


def _entities(scope: str, value: Any) -> dict[tuple[bytes, str, bytes], bytes]:
    entities = {}
    for entity in _roles(value):
        kind = str(entity.get("type") or "")
        name = str(entity.get("name") or "").strip().casefold()
        if kind in _NAMED_TYPES and 2 <= len(name) <= 160 and name not in _GENERIC:
            key = entity_identity(entity.get("entity_id"), name)
            entities[memory_bytes(scope), kind, memory_bytes(key)] = memory_bytes(name)
    return entities


def entity_identity(identity: Any, name: str) -> str:
    # Explicit IDs and name-only candidates never collapse into one another.
    key = identity.strip() if isinstance(identity, str) else ""
    return "id:" + key if 0 < len(key) <= 160 else "name:" + name


def _mentions(query: str, name: str) -> bool:
    return relation_mentions(memory_bytes(query), memory_bytes(name))


def relation_paths(
    query: str, rows: list[dict[str, Any]], *, max_hops: int
) -> tuple[dict[RecordKey, list[dict[str, Any]]], bool]:
    """Return shortest evidence paths and whether the traversal exhausted its budget."""
    if max_hops <= 0:
        return {}, False
    by_key = {key: row for row in memory_records(rows)[0] if all(key := record_key(row))}
    keys = sorted(by_key)
    entities = [_entities(key[0], by_key[key].get("value")) for key in keys]
    hits, truncated = relation_walk(memory_bytes(query.casefold()), entities, ceil(min(3, max_hops)))
    paths: dict[RecordKey, list[dict[str, Any]]] = {}
    for index, parent, kind, recorded, name in hits:
        key = keys[index]
        row = by_key[key]
        prefix = paths[keys[parent]] if parent is not None else []
        evidence = {
            "memory_id": key[1],
            "scope": key[0],
            "revision": row.get("revision"),
            "via_entity": name.decode("utf-8", "surrogatepass"),
            "entity_type": kind,
            "identity_basis": "recorded_id" if recorded else "typed_name_candidate",
            "statement": row.get("statement"),
        }
        paths[key] = [*prefix, evidence]
    return paths, truncated


def parse_as_of(value: str) -> datetime:
    """Reject naive or invalid timestamps instead of guessing a timezone."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be text")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("as_of requires an explicit UTC offset")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("as_of UTC conversion is out of range") from exc


def snapshot_at(record: dict[str, Any], as_of: datetime) -> tuple[dict[str, Any] | None, bool]:
    """Read an earlier recorded revision, not historical real-world validity.

    Revoked/rejected current records never reappear through time travel.
    Old records with ambiguous wall-clock timestamps are reported unavailable.
    The returned bool marks unavailable/invalid revision-time evidence.
    """
    if not is_recallable_memory(record):
        return None, False
    current = record
    history = record.get("history") or []
    if not isinstance(history, list):
        return None, True
    ends_at: datetime | None = None
    for index in range(len(history), -1, -1):
        try:
            starts_at = parse_as_of(current.get("recorded_at_utc"))
        except ValueError:
            return None, True
        if ends_at is not None and starts_at > ends_at:
            return None, True
        if as_of >= starts_at:
            if not is_recallable_memory(current):
                return None, False
            return {
                **{key: value for key, value in current.items() if key != "history"},
                "scope": record.get("scope"),
                "recorded_from": starts_at.isoformat(),
                "recorded_until": ends_at.isoformat() if ends_at else None,
            }, False
        if index == 0:
            return None, False
        event = history[index - 1]
        previous = event.get("previous") if isinstance(event, dict) else None
        if not isinstance(previous, dict) or previous.get("memory_id") != record.get("memory_id"):
            return None, True
        if (
            not isinstance(current.get("revision"), int)
            or not isinstance(previous.get("revision"), int)
            or previous["revision"] + 1 != current["revision"]
        ):
            return None, True
        ends_at, current = starts_at, previous
    return None, True


def validity_bounds(value: Any) -> tuple[datetime | None, datetime | None]:
    """Explicit business-time interval; never infer it from recording time."""
    if not isinstance(value, dict):
        return None, None
    cardinality = value.get("relation_cardinality")
    if cardinality is not None and cardinality not in ("one", "many"):
        raise ValueError("relation_cardinality must be one or many")
    if "relation_validity" not in value:
        return None, None
    interval = value["relation_validity"]
    if not isinstance(interval, dict) or set(interval) - {"effective_from", "effective_until"}:
        raise ValueError("invalid relation_validity")
    start, end = interval.get("effective_from"), interval.get("effective_until")
    start = parse_as_of(start) if start is not None else None
    end = parse_as_of(end) if end is not None else None
    if start is None and end is None:
        raise ValueError("relation_validity needs an explicit bound")
    if start is not None and end is not None and start >= end:
        raise ValueError("relation validity interval is empty or reversed")
    return start, end


def validate_relation_value(value: Any) -> dict[str, Any] | None:
    try:
        validity_bounds(value)
    except ValueError as exc:
        return {"success": False, "error_code": "memory_invalid_relation_validity", "message": str(exc)}
    entities = value.get("entities") if isinstance(value, dict) else None
    if isinstance(entities, list) and any(
        isinstance(e, dict) and not isinstance(e.get("role"), (str, type(None))) for e in entities
    ):
        return {
            "success": False,
            "error_code": "memory_invalid_entity_role",
            "message": "entity role must be text",
        }
    return None


def _relation_key(row: dict[str, Any]) -> tuple[tuple[str, str, str, str], str] | None:
    value = row.get("value")
    if not isinstance(value, dict):
        return None
    predicate, object_text = value.get("predicate"), value.get("object")
    if not isinstance(predicate, str) or not isinstance(object_text, str):
        return None
    entities = _roles(value)
    subject = next((e for e in entities if e["role"] == "subject"), None)
    if subject is None or not predicate.strip() or not object_text.strip():
        return None
    name = str(subject.get("name") or "").strip().casefold()
    kind = str(subject.get("type") or "")
    if kind not in _NAMED_TYPES or not name or name in _GENERIC:
        return None
    subject_key = entity_identity(subject.get("entity_id"), name)
    obj = next((e for e in entities if e["role"] == "object"), {})
    object_key = entity_identity(obj.get("entity_id"), object_text.strip().casefold())
    scope = record_key(row)[0] or "owner"
    return (scope, kind, subject_key, predicate.strip().casefold()), object_key


def select_effective_records(
    rows: list[dict[str, Any]],
    *,
    at: datetime | None = None,
    require_explicit: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Filter effective records and quarantine explicit single-valued conflicts.

    Callers must provide only one authorized owner's records, or scope-tagged
    records from the same authorized access context. No record is mutated.
    """
    instant = at or datetime.now(UTC)
    records, structured = memory_records(rows)
    if not structured:
        return ([], [], len(records)) if require_explicit else (records, [], 0)
    eligible: list[dict[str, Any]] = []
    unavailable = 0
    groups: dict[tuple[str, str, str, str], list[tuple[dict[str, Any], str]]] = defaultdict(list)
    for row in records:
        try:
            start, end = validity_bounds(row.get("value"))
        except ValueError:
            unavailable += 1
            continue
        if require_explicit and start is None and end is None:
            unavailable += 1
            continue
        if (start is not None and instant < start) or (end is not None and instant >= end):
            continue
        eligible.append(row)
        relation = _relation_key(row)
        if relation is not None:
            key, object_key = relation
            groups[key].append((row, object_key))
    withheld: set[RecordKey] = set()
    conflicts: list[dict[str, Any]] = []
    for key, candidates in sorted(groups.items()):
        if len({obj for _, obj in candidates}) <= 1:
            continue
        if not any(row["value"].get("relation_cardinality") == "one" for row, _ in candidates):
            continue
        withheld.update(record_key(row) for row, _ in candidates)
        conflicts.append(
            {
                "scope": key[0],
                "predicate": key[3],
                "memory_ids": sorted(str(row.get("memory_id") or "") for row, _ in candidates),
                "resolution": "review_required",
            }
        )
    if withheld:
        eligible = [row for row in eligible if record_key(row) not in withheld]
    return eligible, conflicts, unavailable


def relation_write_conflicts(
    rows: list[dict[str, Any]], candidate: dict[str, Any]
) -> list[dict[str, Any]]:
    """Find overlapping explicit singleton assertions in one owner transaction.

    An unbounded interval is not evidence of succession. Never pick a winner,
    merge typed names with IDs, or infer cardinality for a many-valued relation.
    Historical non-overlapping intervals may coexist.
    """
    relation = _relation_key(candidate)
    if relation is None:
        return []
    key, object_key = relation
    value = candidate["value"]
    start, end = validity_bounds(value)
    singleton = value.get("relation_cardinality") == "one"
    conflicts: list[dict[str, Any]] = []
    for row in memory_records(rows)[0]:
        if row.get("memory_id") == candidate.get("memory_id"):
            continue
        other = _relation_key(row)
        if other is None or other[0] != key or other[1] == object_key:
            continue
        other_value = row["value"]
        if not singleton and other_value.get("relation_cardinality") != "one":
            continue
        try:
            other_start, other_end = validity_bounds(other_value)
        except ValueError:
            # Existing invalid intervals cannot safely establish non-overlap.
            other_start, other_end = None, None
        if end is not None and other_start is not None and end <= other_start:
            continue
        if other_end is not None and start is not None and other_end <= start:
            continue
        conflicts.append(
            {"memory_id": str(row["memory_id"]), "revision": int(row.get("revision") or 1)}
        )
    return sorted(conflicts, key=lambda item: item["memory_id"])
