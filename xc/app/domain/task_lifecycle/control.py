"""Retry, approval, crash and idempotency decisions shared by task writers."""

from __future__ import annotations

import json
import random
import sys
from typing import Any

from pydantic_core import from_json
from sqlalchemy import text
from sqlalchemy.orm import Session
from xcagi_core import RETRYABLE_CODES as RETRYABLE_CODES
from xcagi_core import queue_claim, queue_settle, strict_receipt_json_safe, unique_json_object
from xcagi_core import queue_remember as remember

from app.domain.task_lifecycle.machine import (
    DEFAULT_MAX_ATTEMPTS,
    retry_delay_seconds,
)


def claim_target(recovered: bool, unverified: bool, attempts: int) -> tuple[str, str]:
    return queue_claim(recovered, unverified, int(attempts or 0) >= DEFAULT_MAX_ATTEMPTS)


class TaskLifecycleError(ValueError):
    """A writer asked for a retry, approval or idempotency outcome the machine refuses."""


def jittered_delay(retry_number: int, *, jitter_ratio: float, rng: random.Random) -> float:
    """Delay(n) = min(1 * 2^(n-1), 30), then symmetric jitter."""
    base = retry_delay_seconds(retry_number)
    ratio = max(0.0, float(jitter_ratio))
    if ratio == 0:
        return base
    return max(0.0, base + rng.uniform(-base * ratio, base * ratio))


def settle_target(
    state: str, error_code: str, attempts: int, *, open_effects: bool
) -> tuple[str, str]:
    from app.domain.task_lifecycle.adapters import canonical_execution_state

    return queue_settle(
        canonical_execution_state(state),
        str(error_code or ""),
        int(attempts) < DEFAULT_MAX_ATTEMPTS,
        open_effects,
    )


def empty_body() -> dict[str, Any]:
    return {
        "effects": [],
        "approver": "",
        "approval_requested_at": "",
        "history": [],
        "available_at": "",
    }


def record_queue_event(
    book: MemoryBook | SessionBook,
    row: Any,
    at: str,
    source: str,
    target: str,
    code: str,
    owner: str,
) -> None:
    tenant = str(row.tenant_id or "")
    body = book.get("agent", tenant, row.run_id)
    remember(body, at=at, source=source, target=target, code=code, actor=owner)
    if code != "task_enqueued":
        body["history"][-1]["execution_count"] = int(row.execution_count or 0)
    book.put("agent", tenant, row.run_id, body)


def approval_actor_allowed(body: dict[str, Any], actor: str) -> bool:
    approver = str(body.get("approver") or "")
    if not str(actor or "").strip():
        return False
    return not approver or approver == actor


class MemoryBook:
    """In-process lifecycle log for the in-memory queue."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.idem: dict[tuple[str, str, str], tuple[str, str]] = {}

    def get(self, module: str, tenant: str, task_id: str) -> dict[str, Any]:
        return self.rows.setdefault((module, tenant, task_id), empty_body())

    def put(self, module: str, tenant: str, task_id: str, body: dict[str, Any]) -> None:
        self.rows[(module, tenant, task_id)] = body

    def claim_key(self, module: str, tenant: str, key: str, fingerprint: str, task_id: str) -> str:
        slot = (module, tenant, key)
        current = self.idem.get(slot)
        if current is None:
            self.idem[slot] = (fingerprint, task_id)
            return ""
        if current[0] != fingerprint:
            raise TaskLifecycleError("幂等键与已有任务内容冲突")
        return current[1]


def _unique_receipt_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return unique_json_object(pairs, "duplicate lifecycle receipt field")


class SessionBook:
    """Lifecycle log stored in the same database as the task row."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def get(
        self, module: str, tenant: str, task_id: str, *, strict: bool = False
    ) -> dict[str, Any]:
        row = self._db.execute(
            text(
                "SELECT body_json FROM task_lifecycle_records "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id"
            ),
            {"m": module, "t": tenant, "id": task_id},
        ).first()
        return self.decode_body(row[0] if row is not None else None, strict=strict)

    @staticmethod
    def decode_body(payload: str | None, *, strict: bool = False) -> dict[str, Any]:
        if payload is None:
            return empty_body()
        try:
            if strict:
                # Keep one strict receipt contract. Only a proven, bounded,
                # original JSON document can use the existing native decoder.
                # The historical path remains authoritative for unsupported
                # numbers, deep/legacy JSON, invalid Unicode and diagnostics.
                loaded = None
                if sys.getrecursionlimit() >= 1000 and strict_receipt_json_safe(payload):
                    try:
                        loaded = from_json(payload, allow_inf_nan=False, cache_strings=False)
                    except (ValueError, RecursionError):
                        pass
                if loaded is None:
                    loaded = json.loads(payload, object_pairs_hook=_unique_receipt_fields)
                    json.dumps(loaded, ensure_ascii=False, allow_nan=False).encode("utf-8")
            else:
                loaded = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            if strict:
                raise TaskLifecycleError("审批原始回执无效，需核对原始记录") from exc
            raise
        if strict and (
            not isinstance(loaded, dict) or not isinstance(loaded.get("history", []), list)
        ):
            raise TaskLifecycleError("审批原始回执无效，需核对原始记录")
        if strict:
            effects = loaded.get("effects", [])
            if not isinstance(effects, list) or any(
                not isinstance(effect, str) or not effect.strip() for effect in effects
            ):
                raise TaskLifecycleError("原执行回执格式异常，需核对原始记录")
        return loaded if isinstance(loaded, dict) else empty_body()

    def put(self, module: str, tenant: str, task_id: str, body: dict[str, Any]) -> None:
        payload = json.dumps(body, ensure_ascii=False, sort_keys=True)
        self._db.execute(
            text(
                "INSERT INTO task_lifecycle_records(module, tenant_id, task_id, body_json) "
                "VALUES (:m, :t, :id, :body) "
                "ON CONFLICT(module, tenant_id, task_id) DO UPDATE SET body_json=:body"
            ),
            {"m": module, "t": tenant, "id": task_id, "body": payload},
        )

    def claim_key(self, module: str, tenant: str, key: str, fingerprint: str, task_id: str) -> str:
        # The unique key arbitrates concurrent processes. Keep this insert in
        # the caller's task transaction so losing admissions read a committed
        # original task, and a rolled-back admission does not consume the key.
        inserted = self._db.execute(
            text(
                "INSERT INTO task_lifecycle_idempotency"
                "(module, tenant_id, idem_key, fingerprint, task_id) "
                "VALUES (:m, :t, :k, :f, :id) "
                "ON CONFLICT(module, tenant_id, idem_key) DO NOTHING RETURNING task_id"
            ),
            {"m": module, "t": tenant, "k": key, "f": fingerprint, "id": task_id},
        ).first()
        if inserted is not None:
            return ""
        row = self._db.execute(
            text(
                "SELECT fingerprint, task_id FROM task_lifecycle_idempotency "
                "WHERE module=:m AND tenant_id=:t AND idem_key=:k"
            ),
            {"m": module, "t": tenant, "k": key},
        ).one()
        if str(row[0]) != fingerprint:
            raise TaskLifecycleError("幂等键与已有任务内容冲突")
        return str(row[1])
