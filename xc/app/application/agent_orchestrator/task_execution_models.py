"""Shared types for durable Agent task execution repositories."""

from __future__ import annotations

import copy
import random
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

import xcagi_core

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
    APPROVAL_STATES,
    LEASED_STATES,
    canonical_execution_state,
    execution_transition_allowed,
)
from app.domain.task_lifecycle.control import (
    TaskLifecycleError,
    jittered_delay,
    remember,
    settle_target,
)
from app.domain.task_lifecycle.machine import TERMINAL, TaskState
from app.domain.task_lifecycle.results import (
    execution_result_outcome_unknown,
    execution_result_pending_state,
)

if TYPE_CHECKING:
    from sqlalchemy import Table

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


def _pending(receipt: dict[str, Any], check: bool = True) -> str | None:
    # Embedded execution summaries can prove uncertainty, but do not impose a wait.
    if execution_result_outcome_unknown(receipt, include_execution=True):
        return None
    return execution_result_pending_state(receipt) if check else ""


def _token(status: str) -> str:
    return status if isinstance(status, str) and status.isascii() else ""


def dispatched_run_state(run: AgentRun) -> tuple[str, str]:
    from app.application.agent_orchestrator.result_verification import verified_step_output

    receipt = _step_results(run, (verified_step_output(run, s) for s in run.steps if s.output))
    pending = None if _manual_reconciliation(run) else _pending(receipt)
    status = str(run.status or "").strip().lower()
    clarify = run.status == "waiting_user" and _clarification_wait(run)
    return xcagi_core.dispatched_state(_token(status), status == run.status, clarify, pending)


def xiaox_queue_outcome(result: dict[str, Any]) -> tuple[str, str]:
    state = _token(str(result.get("execution_state") or "").strip())
    completed = state == "completed" and result.get("ok") is True
    pending = _pending(result, completed)
    error = result.get("error_code")
    status, code = xcagi_core.xiaox_outcome(
        state,
        pending is None,
        completed and not pending,
        result.get("requires_token") is True,
        result.get("needs_user_input") is True,
        bool(error),
    )
    return status, code if code is not None else str(error or "")


def cross_module_queue_outcome(run: AgentRun, receipt: dict[str, Any]) -> tuple[str, str]:
    context = run.metadata.get("runtime_context")
    checkpoint = isinstance(context, dict) and isinstance(
        context.get("cross_module_checkpoint"), dict
    )
    success = receipt.get("success")
    return xcagi_core.cross_module_outcome(
        _token(run.status),
        _pending(receipt) == "" and receipt.get("workflow_executed") is True,
        checkpoint,
        success if isinstance(success, bool) else None,
    )


def same_execution_run(run: AgentRun | None, execution: Any) -> bool:
    return run is not None and (
        run.run_id,
        run.user_id,
        tenant_id_of_run(run),
        task_id_of_run(run),
    ) == (
        execution.run_id,
        execution.user_id,
        str(execution.tenant_id or ""),
        execution.task_id,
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


def _approval_timeout_run(
    run: AgentRun | None, execution: Any, *, current: str, requested_at: str
) -> AgentRun | None:
    """Bind the queue's actual timeout to its original run without changing execution."""
    if (
        not same_execution_run(run, execution)
        or run is None
        or run.status != "waiting_user"
        or run.metadata.get("runtime_type") == "xiaox"
    ):
        return None
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    if run_state_dimensions(run)["approval_status"] != "pending":
        return None
    updated = copy.deepcopy(run)
    updated.metadata["approval_timeout"] = {
        "auto_approved": False,
        "at": current,
        "requested_at": requested_at,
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
    return AgentTaskExecution(
        run_id=str(record.run_id),
        task_id=str(record.task_id),
        user_id=str(record.user_id),
        tenant_id=str(record.tenant_id or ""),
        state=cast(ExecutionState, canonical_execution_state(str(record.state))),
        priority=int(record.priority if record.priority is not None else 100),
        available_at=str(record.available_at or ""),
        lease_owner=str(record.lease_owner or ""),
        lease_expires_at=str(record.lease_expires_at or ""),
        heartbeat_at=str(record.heartbeat_at or ""),
        execution_count=int(record.execution_count or 0),
        recovery_count=int(record.recovery_count or 0),
        requested_by=str(record.requested_by or ""),
        last_error_code=str(record.last_error_code or ""),
        created_at=str(record.created_at or ""),
        updated_at=str(record.updated_at or ""),
        finished_at=str(record.finished_at or ""),
    )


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


def valid_claim(owner: str | None, count: int | None) -> bool:
    return bool(owner) and type(count) is int and count > 0


def owns_lease(row: Any, owner: str | None, count: int | None, now: str) -> bool:
    return bool(
        valid_claim(owner, count)
        and row.state in LEASED_STATES
        and row.lease_owner == owner
        and row.execution_count == count
        and row.lease_expires_at
        and row.lease_expires_at > now
    )


def queue_transition(source: str, target: str) -> str | None:
    """None rejects the command. The empty target preserves the current receipt."""
    return xcagi_core.queue_transition(
        _token(str(source or "").strip().lower()), _token(str(target or "").strip().lower())
    )


def lease_fields(now: str, seconds: float) -> dict[str, str]:
    return {"heartbeat_at": now, "lease_expires_at": _deadline(now, seconds), "updated_at": now}


def claim_fields(row: Any, owner: str, now: str, seconds: float, recovered: bool) -> dict[str, Any]:
    """Pass the SQL model to increment the live counters in the fenced UPDATE."""
    return {
        **lease_fields(now, seconds),
        "state": "running",
        "lease_owner": str(owner or ""),
        "execution_count": row.execution_count + 1,
        "recovery_count": row.recovery_count + int(recovered),
    }


def parked_fields(state: str, code: str, now: str) -> dict[str, str | None]:
    # An unknown effect is parked without a lease or a business completion time.
    return {**released_fields(state, code, now), "finished_at": now if state in TERMINAL else None}


def approval_timeout_fields(now: str) -> dict[str, str]:
    return {
        "state": "rejected", "last_error_code": "approval_timeout",
        "finished_at": now, "updated_at": now,
    }


def remember_approval_timeout(body: dict[str, Any], previous: str, now: str) -> None:
    remember(body, at=now, source=previous, target="rejected", code="approval_timeout", actor="")


def record_open_effect(body: dict[str, Any], effect_id: str) -> None:
    body["effects"] = sorted(set(body.get("effects") or []) | {str(effect_id or "dispatch")})


def released_fields(state: str, code: str, now: str) -> dict[str, str | None]:
    return {
        "state": state,
        "lease_owner": None,
        "lease_expires_at": None,
        "heartbeat_at": None,
        "last_error_code": code[:64] or None,
        "updated_at": now,
    }


def enqueue_fields(now: str, priority: int, requested_by: str) -> dict[str, str | int | None]:
    return {
        **released_fields("queued", "", now),
        "available_at": now,
        "priority": int(priority),
        "requested_by": str(requested_by or "") or None,
        "finished_at": None,
    }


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
    state, code = settle_target(requested, code, count, open_effects=bool(body.get("effects")))
    values = released_fields(state, code, now)
    if state == "queued" and requested == "failed":
        delay = jittered_delay(count, jitter_ratio=jitter_ratio, rng=rng)
        values["available_at"] = body["available_at"] = _deadline(now, delay)
        values["finished_at"] = None
    elif state in TERMINAL:
        values["finished_at"] = now
    if code != "needs_verification":
        body["effects"] = []
    if state in APPROVAL_STATES:
        body["approver"] = (
            approver if approver is not None else body.get("approver") or row.user_id or ""
        )
        if (
            not preserve_paused_deadline
            or row.state != "paused"
            or "approval_requested_at" not in body
        ):
            body["approval_requested_at"] = now
    remember(body, at=now, source=row.state, target=state, code=code, actor="")
    return values
