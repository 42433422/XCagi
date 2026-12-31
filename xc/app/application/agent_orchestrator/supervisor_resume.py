"""Bounded original-task handoff from diagnostic observation.

This module cannot claim a task, grant a tool, cancel a child, or retry effects.
Only an independently proven no-effect failure may ask the existing Xiaox
receipt continuation path to reconcile its exact original parent.
"""

from __future__ import annotations

from app.application.agent_orchestrator.run_diagnostic_evidence import (
    normalize_diagnostic_timestamp,
)
from app.application.agent_orchestrator.task_context import task_id_of_run
from app.application.agent_orchestrator.task_execution_models import same_execution_run
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run


def _scope(run):
    return run.user_id, tenant_id_of_run(run), mod_id_of_run(run)


def _context(run):
    value = run.metadata.get("runtime_context")
    return value if isinstance(value, dict) else {}


def recover_stalled_employee_parent(repository, observed, execution, *, now: float, stale_after_seconds: float,
                                     stopped=lambda: False) -> int:
    """Re-read original identities, never use a stale observation to advance a run.

    Original continuation handles receipt binding, parent CAS, pause, pending
    auth/approval and open effects. Unknown or still active work remains an
    ordinary diagnostic issue, not an invitation to replay.
    """
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.infrastructure.xiaox.policy import resume_ready_xiaox_runs
    from app.infrastructure.xiaox.receipts import failed_execution_receipt

    if not isinstance(repository, SQLAlchemyAgentRunRepository) or stopped() or execution is None:
        return 0
    if observed.status != "failed" or not same_execution_run(observed, execution):
        return 0
    if execution.lease_owner or execution.lease_expires_at:
        return 0
    # The original queue can provisionally label a bound refusal "unknown"
    # until its open-effect ledger is reconciled. Permit only this exact
    # projection to reach the original locked verifier below. It alone can
    # clear the corresponding effect marker; genuine unknown remains blocked.
    if execution.state != "failed" and not (
        execution.state == "unknown" and execution.last_error_code == "needs_verification"
    ):
        return 0
    instant = normalize_diagnostic_timestamp(observed.updated_at)
    if instant is None or now - instant < max(1.0, stale_after_seconds):
        return 0
    state = _context(observed)
    parent_id = state.get("parent_run_id")
    if not isinstance(parent_id, str) or not parent_id or parent_id == observed.run_id:
        return 0
    # Do not infer the delegated identity from the prose or a reported employee label.
    child = repository.get(observed.run_id)
    parent = repository.get(parent_id)
    if (child is None or parent is None or parent.intent != "xiaox.runtime"
        or child.status != "failed" or child.updated_at != observed.updated_at
        or _scope(child) != _scope(parent)
        or _context(child).get("parent_run_id") != parent.run_id
        or _context(child).get("_actor_authorization") != _context(parent).get("_actor_authorization")
        or not isinstance(_context(parent).get("_actor_authorization"), dict)):
        return 0
    runtime = parent.metadata.get("xiaox_runtime")
    if not isinstance(runtime, dict) or runtime.get("waiting_input") or runtime.get("coordinator_active"):
        return 0
    if parent.status in {"paused", "cancelled", "rejected", "completed", "waiting_input",
                         "waiting_auth", "unknown", "failed"}:
        return 0
    calls = runtime.get("calls")
    if not isinstance(calls, dict):
        return 0
    matches = [row for row in calls.values() if isinstance(row, dict)
               and row.get("child_run_id") == child.run_id
               and row.get("child_task_id") == task_id_of_run(child)
               and row.get("tool_id") == "employee" and row.get("action") == "execute"]
    if len(matches) != 1:
        return 0
    if failed_execution_receipt(child) is None or requires_retry_reconciliation(child) or stopped():
        return 0
    # This is the existing same-parent authority/receipt/queue-CAS boundary.
    # It deduplicates with the ordinary periodic continuation observer and
    # rechecks all child effects; no second scheduler or side-effect retry.
    return resume_ready_xiaox_runs(repository=repository, stopped=stopped, settled_child=child, limit=1)
