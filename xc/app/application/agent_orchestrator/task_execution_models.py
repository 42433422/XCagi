"""Shared types for durable Agent task execution repositories."""

from __future__ import annotations

import copy
import random
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

import xcagi_core
from xcagi_core import owns_lease as owns_lease
from xcagi_core import valid_claim as valid_claim

from app.application.agent_orchestrator.run_audit_scope import (
    _clarification_wait,
    _manual_reconciliation,
    _step_results,
)
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_context import task_id_of_run
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.application.agent_orchestrator.task_progress import _WAIT_STATES, _wait_reason
from app.domain.task_lifecycle.adapters import (
    LEASED_STATES,
    canonical_execution_state,
    execution_transition_allowed,
)
from app.domain.task_lifecycle.control import (
    MemoryBook,
    SessionBook,
    TaskLifecycleError,
    jittered_delay,
    remember,
)
from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS, TaskState
from app.domain.task_lifecycle.results import StepOutputs, execution_queue_pending

if TYPE_CHECKING:
    from sqlalchemy import Table
    from sqlalchemy.orm import Session

ExecutionState = TaskState | Literal["claimed", "completed"]


def can_park_unclaimed_execution(row: Any) -> bool:
    return bool(
        row is not None
        and row.state not in LEASED_STATES
        and not row.lease_owner
        and not row.lease_expires_at
        and execution_transition_allowed(row.state, "paused")
    )


def resumed_execution_state(run: AgentRun) -> str:
    """Restore the queue wait without granting approval or consuming an answer."""
    if run.status != "waiting_user":
        return run.status
    # Keep legacy, unclassified gates on the existing approval path.
    return _WAIT_STATES.get(_wait_reason(run), "waiting_approval")


def _token(status: str) -> str:
    return status if isinstance(status, str) and status.isascii() else ""


def dispatched_run_state(run: AgentRun) -> tuple[str, str]:
    from app.application.agent_orchestrator.result_verification import verified_step_output

    receipt = _step_results(run, (verified_step_output(run, s) for s in run.steps if s.output))
    pending = None if _manual_reconciliation(run) else execution_queue_pending(receipt)
    status = str(run.status or "").strip().lower()
    clarify = run.status == "waiting_user" and _clarification_wait(run)
    return xcagi_core.dispatched_state(_token(status), status == run.status, clarify, pending)


def xiaox_queue_outcome(result: dict[str, Any]) -> tuple[str, str]:
    state = _token(str(result.get("execution_state") or "").strip())
    status, code = xcagi_core.queue_xiaox(state, result, StepOutputs)
    return status, code if code is not None else str(result.get("error_code") or "")


def cross_module_queue_outcome(run: AgentRun, receipt: dict[str, Any]) -> tuple[str, str]:
    context = run.metadata.get("runtime_context")
    checkpoint = isinstance(context, dict) and isinstance(
        context.get("cross_module_checkpoint"), dict
    )
    success = receipt.get("success")
    return xcagi_core.cross_module_outcome(
        _token(run.status),
        execution_queue_pending(receipt) == "" and receipt.get("workflow_executed") is True,
        checkpoint,
        success if isinstance(success, bool) else None,
    )


def claim_enqueue_key(book: MemoryBook | SessionBook, run: AgentRun, key: str, fingerprint: str) -> str:
    if not key:
        return ""
    return book.claim_key("agent", tenant_id_of_run(run), key, fingerprint or run.message, run.run_id)


def execution_identity(run: AgentRun) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "task_id": task_id_of_run(run),
        "user_id": run.user_id,
        "tenant_id": tenant_id_of_run(run),
    }


def same_execution_run(run: AgentRun | None, execution: Any) -> bool:
    return run is not None and xcagi_core.queue_same_run(
        execution, run.run_id, run.user_id, tenant_id_of_run(run), task_id_of_run(run)
    )


class ExecutionControlConflict(ValueError):
    """A scoped command conflicts with the original execution receipt."""


class ExecutionIdentityConflict(ExecutionControlConflict):
    """The stored queue row cannot be controlled by this run."""


def require_execution_identity(run: AgentRun, row: Any) -> None:
    if row is not None and not same_execution_run(run, row):
        raise ExecutionIdentityConflict("执行回执与原任务身份不一致，请核对原任务")


def cancellation_preserves_unknown(row: Any) -> bool:
    state = canonical_execution_state(row.state)
    if state == "unknown":
        return True
    if not execution_transition_allowed(state, "cancelled"):
        raise ExecutionControlConflict("已有执行回执不允许取消，请核对原任务")
    return False


def approval_window(
    body: dict[str, Any], updated_at: str | None, current: str, timeout: float, scan: bool
) -> tuple[str, bool] | None:
    """Skip future deadlines only on sweeps. Direct decisions must verify the parent."""
    started = approval_request_time(body, updated_at)
    due = approval_deadline_elapsed(started, current, timeout, expiry_scan=scan)
    return (started, due) if due or not scan else None


def approval_expiry(
    run: AgentRun | None, execution: Any, *, standalone: bool, due: bool, expiry_scan: bool
) -> str:
    from app.application.agent_orchestrator.run_state_dimensions import (
        _approval_status,
        _child_receipts,
    )

    action = xcagi_core.queue_approval_expiry(
        run, execution, standalone, due, same_execution_run,
        lambda original: _approval_status(original, _child_receipts(original)),
    )
    if action is None and not expiry_scan:
        raise TaskLifecycleError("审批关联的原任务无法核实，请核对原件")
    return action or "pending"


def approval_timeout_run(run: AgentRun, execution: Any, current: str, started: str) -> AgentRun:
    """Stage evidence only for a verified, pending original approval."""
    updated = copy.deepcopy(run)
    updated.metadata["approval_timeout"] = {
        "auto_approved": False,
        "at": current,
        "requested_at": started,
        "task_id": execution.task_id,
        "run_id": execution.run_id,
        "execution_count": int(execution.execution_count or 0),
        "step_ids": [step.step_id for step in run.steps if step.status == "waiting_user"],
    }
    updated.add_event(
        "approval.timed_out",
        "审批已超时，原步骤未自动执行",
        dict(updated.metadata["approval_timeout"]),
    )
    return updated


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def approval_request_time(body: dict[str, Any], updated_at: str | None = None) -> str:
    """Only a missing legacy value can use the original queue row's timestamp."""
    stored = body.get("approval_requested_at")
    if stored is None or stored == "":
        return updated_at or ""
    # Values of the wrong JSON type must never become a usable timestamp.
    return stored if isinstance(stored, str) else ""


def approval_deadline_elapsed(
    requested_at: str, current: str, timeout_seconds: float, *, expiry_scan: bool = False
) -> bool:
    """A sweep may leave an unreadable request pending; a decision needs its original time."""
    observed = _parse_timestamp(current)
    try:
        started = _parse_timestamp(requested_at)
    except ValueError as exc:
        if expiry_scan:
            return False
        raise TaskLifecycleError("审批申请时间无效，需核对原始记录") from exc
    return (observed - started).total_seconds() >= timeout_seconds


def _deadline(now: str, seconds: float) -> str:
    return (_parse_timestamp(now) + timedelta(seconds=max(1.0, float(seconds)))).isoformat()


@dataclass
class AgentTaskExecution:
    run_id: str
    task_id: str
    user_id: str
    tenant_id: str = ""
    state: ExecutionState = "queued"
    priority: int = 100
    available_at: str = ""
    lease_owner: str = ""
    lease_expires_at: str = ""
    heartbeat_at: str = ""
    execution_count: int = 0
    recovery_count: int = 0
    requested_by: str = ""
    last_error_code: str = ""
    created_at: str = ""
    updated_at: str = ""
    finished_at: str = ""

    def to_dict(self) -> dict[str, str | int]:
        return {field.name: getattr(self, field.name) for field in fields(AgentTaskExecution)}


class TaskExecutionRepository(Protocol):
    def enqueue(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
    ) -> AgentTaskExecution: ...

    def enqueue_waiting_approval(
        self,
        run: AgentRun,
        *,
        requested_by: str = "",
        priority: int = 100,
        approver: str = "",
    ) -> AgentTaskExecution: ...

    def get(self, run_id: str) -> AgentTaskExecution | None: ...

    def list_for_run_ids(self, run_ids: list[str]) -> dict[str, AgentTaskExecution]: ...

    def claim(
        self,
        owner_id: str,
        *,
        lease_seconds: float,
        now: str | None = None,
        run_id: str | None = None,
        tenant_id: str | None = None,
    ) -> AgentTaskExecution | None: ...

    def heartbeat(
        self,
        run_id: str,
        owner_id: str,
        *,
        execution_count: int,
        lease_seconds: float,
        now: str | None = None,
    ) -> bool: ...

    def finish(
        self,
        run_id: str,
        owner_id: str,
        state: str,
        *,
        execution_count: int,
        error_code: str = "",
    ) -> AgentTaskExecution | None: ...

    def mark_open_effect(
        self,
        run_id: str,
        effect_id: str = "dispatch",
        *,
        owner_id: str,
        execution_count: int,
    ) -> bool: ...

    def transition(
        self,
        run_id: str,
        state: str,
        *,
        error_code: str = "",
        expected_run: AgentRun | None = None,
    ) -> AgentTaskExecution | None: ...

    def lifecycle(self, run_id: str) -> dict[str, object]: ...

    def clear(self) -> None: ...


def record_to_execution(record: Any) -> AgentTaskExecution:
    return xcagi_core.queue_record_model(record, canonical_execution_state, AgentTaskExecution)


def projected_execution_records(records: Iterable[Any]) -> dict[str, AgentTaskExecution]:
    return xcagi_core.queue_record_models(records, canonical_execution_state, AgentTaskExecution)


def _execution_schema_tables() -> tuple[Table, ...]:
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord

    return (
        cast("Table", AgentTaskExecutionRecord.__table__),
        cast("Table", TaskLifecycleRecord.__table__),
        cast("Table", TaskLifecycleIdempotency.__table__),
    )


def ensure_execution_schema(
    repo: Any, *, tables_for_repository: Callable[[], tuple[Table, ...]] = _execution_schema_tables
) -> None:
    if not repo._auto_create:
        return
    with repo._schema_lock:
        with repo._session_scope(read_only=True) as db:
            from sqlalchemy import Engine

            from app.db.bootstrap.orm_tables import _serialized_schema_bind
            from app.db.db_base import Base

            bind = db.get_bind()
            if repo._schema_ready and repo._schema_bind is bind:
                return
            tables = tables_for_repository()
            with _serialized_schema_bind(bind) as schema_bind:
                Base.metadata.create_all(bind=schema_bind, tables=tables, checkfirst=True)
            repo._schema_bind = bind
        # DDL on a caller-owned Connection can still be rolled back later.
        repo._schema_ready = isinstance(bind, Engine)


class ExecutionStorage:
    """One host connection per operation, with schema provisioning before use."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        auto_create: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._auto_create = auto_create
        self._schema_ready = False
        self._schema_bind: object | None = None
        self._schema_lock = threading.RLock()

    def _ensure_schema(self) -> None:
        ensure_execution_schema(self)

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Iterator[Session]:
        self._ensure_schema()
        with self._session_scope(read_only=read_only) as db:
            yield db

    @contextmanager
    def _session_scope(self, *, read_only: bool = False) -> Iterator[Session]:
        factory = self._session_factory
        if factory is None:
            from app.db import HostSessionLocal

            factory = HostSessionLocal
        with closing(factory()) as db:
            try:
                yield db
                if not read_only:
                    db.commit()
            except BaseException as error:
                self._rollback_failed(db, read_only, error)
                raise

    def _rollback_failed(self, db: Session, read_only: bool, error: BaseException) -> None:
        if db.is_active:
            db.rollback()


__all__ = [
    "AgentTaskExecution",
    "ExecutionState",
    "TaskExecutionRepository",
    "cross_module_queue_outcome",
    "dispatched_run_state",
    "ensure_execution_schema",
    "record_to_execution",
    "xiaox_queue_outcome",
]


def queue_transition(source: str, target: str) -> str | None:
    """None rejects the command. The empty target preserves the current receipt."""
    return xcagi_core.queue_transition(
        _token(str(source or "").strip().lower()), _token(str(target or "").strip().lower())
    )


def lease_fields(now: str, seconds: float) -> dict[str, str]:
    return {"heartbeat_at": now, "lease_expires_at": _deadline(now, seconds), "updated_at": now}


def claim_fields(
    row: Any, attempts: int, recovered: bool, unverified: bool,
    current: str, owner: str, seconds: float, clock: Callable[[], str],
) -> tuple[dict[str, Any], str]:
    """Fence eligibility at scan time. Start a lease only after preflight and receipt checks."""
    def lease() -> tuple[str, dict[str, str]]:
        fields = lease_fields(clock(), seconds)
        return str(owner or ""), fields

    return xcagi_core.queue_takeover(
        row, recovered, unverified, int(attempts or 0) >= DEFAULT_MAX_ATTEMPTS, current, lease
    )


def approval_outcome(decision: str) -> tuple[str, str]:
    outcome = xcagi_core.queue_approval(_token(decision))
    if outcome is None:
        raise TaskLifecycleError("未知审批决定")
    return outcome


def approval_timeout_fields(now: str) -> dict[str, str]:
    return {
        "state": "rejected", "last_error_code": "approval_timeout",
        "finished_at": now, "updated_at": now,
    }


def remember_approval_timeout(body: dict[str, Any], previous: str, now: str) -> None:
    remember(body, at=now, source=previous, target="rejected", code="approval_timeout", actor="")


def record_open_effect(body: dict[str, Any], effect_id: str) -> None:
    body["effects"] = sorted(set(body.get("effects") or []) | {str(effect_id or "dispatch")})


def enqueue_fields(
    now: str, priority: int, requested_by: str, previous: str, retryable: bool, approval: bool
) -> dict[str, str | int | None] | None:
    if not xcagi_core.queue_admission(_token(previous), retryable, approval):
        return None
    return {
        **xcagi_core.queue_enqueue(now),
        "priority": int(priority),
        "requested_by": str(requested_by or "") or None,
    }


def stage_enqueue(
    book: MemoryBook | SessionBook, row: Any, previous: str, now: str, approver: str | None
) -> dict[str, Any]:
    """Record admission and any initial approval together under the winning lock or SQL CAS."""
    if previous == "queued" and approver is None:
        return {}
    tenant = str(row.tenant_id or "")
    body = book.get("agent", tenant, row.run_id)
    if previous != "queued":
        remember(body, at=now, source=previous, target="queued", code="task_enqueued", actor=row.requested_by or "")
    patch: dict[str, Any] = {}
    if approver is not None:
        patch, code = xcagi_core.queue_change(
            body, ("waiting_approval", "", False), now, (approver or row.user_id or "", False), None
        )
        remember(body, at=now, source="queued", target=patch["state"], code=code or "approval_required", actor=approver)
    book.put("agent", tenant, row.run_id, body)
    return patch


def execution_update(
    row: Any,
    body: dict[str, Any],
    requested: str,
    code: str,
    now: str,
    *,
    jitter_ratio: float,
    rng: random.Random,
    approver: str | None = None,
    preserve_paused_deadline: bool = False,
) -> dict[str, str | None]:
    """Stage the receipt locally. SQL publishes it only after the fenced update wins."""
    count = int(row.execution_count or 0)
    target = str(requested or "").strip().lower()
    if target == "waiting_approval" and approver is None:
        approver = body.get("approver") or row.user_id or ""

    def retry_at() -> str:
        return _deadline(now, jittered_delay(count, jitter_ratio=jitter_ratio, rng=rng))

    values, _ = xcagi_core.queue_change(
        body, (target, str(code or ""), count < DEFAULT_MAX_ATTEMPTS), now,
        (approver, preserve_paused_deadline and row.state == "paused"),
        retry_at if requested == "failed" else None,
        row.state,
        True,
    )
    return values
