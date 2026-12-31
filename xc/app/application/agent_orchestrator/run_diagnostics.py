"""Observe the existing SQL ledger and open deduplicated support candidates.

This reader never takes a lease, settles a receipt or retries a business action.
It may request the existing original-parent receipt continuation for an independently settled employee failure.
The work-order SSOT owns incident persistence; the cursor is only a bounded scan
hint. Losing it may repeat observations, never create another execution owner.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from xcagi_core import (
    DIAGNOSTIC_ACTIVE as _ACTIVE,
)
from xcagi_core import (
    DIAGNOSTIC_WAITING as _WAITING,
)
from xcagi_core import (
    diagnose_snapshot,
)

from app.application.agent_orchestrator.run_diagnostic_evidence import (
    build_diagnostic_evidence as _evidence,
)
from app.application.agent_orchestrator.run_diagnostic_evidence import (
    diagnostic_digest as _digest,
)
from app.application.agent_orchestrator.run_diagnostic_evidence import (
    normalize_diagnostic_timestamp,
)
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.utils.operational_errors import BOUNDARY_ERRORS

logger = logging.getLogger(__name__)
_LIVE = _ACTIVE | _WAITING


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _scope(run: AgentRun) -> tuple[str, str, str]:
    return tenant_id_of_run(run), run.user_id, mod_id_of_run(run)


def _child_refs(run: AgentRun) -> dict[str, tuple[Any, ...]]:
    runtime = _dict(run.metadata.get("xiaox_runtime"))
    return {
        str(row["child_run_id"]): (*_scope(run), run.run_id, row.get("child_task_id"))
        for row in _dict(runtime.get("calls")).values()
        if isinstance(row, dict) and row.get("child_run_id") and row.get("state") in _LIVE
    }


def diagnose_run(
    run: AgentRun,
    execution: Any = None,
    *,
    now: float,
    stale_after_seconds: float = 300.0,
    missing_child_refs: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Classify structured evidence; a timeout finding is suspicion, not a verdict."""
    outcome = diagnose_snapshot(
        run, execution, now, stale_after_seconds, bool(missing_child_refs), normalize_diagnostic_timestamp
    )
    if outcome is None:
        return None
    layer, kind, code = outcome
    finding = {"layer": layer, "kind": kind, "code": code}
    if kind == "child_receipt_missing":
        finding["missing_child_refs"] = missing_child_refs
    return finding


def _eligible(record, cutoff):
    from sqlalchemy import and_, or_

    return or_(
        record.status.in_(_ACTIVE | {"blocked", "unknown"}),
        and_(record.status.in_(AGENT_TERMINAL_STATES), record.updated_at >= cutoff),
    )


def scan_agent_diagnostics(
    *,
    repository,
    cursor: dict[str, Any],
    stopped: Callable[[], bool] = lambda: False,
    limit: int = 50,
    now: float | None = None,
    stale_after_seconds: float = 300.0,
) -> int:
    """A bounded, fair sweep; export gauges only at the end of a complete sweep.

    A failed candidate write is retried next sweep without starving later runs.
    The work-order key is independent of observed_at and process-local cursors.
    No raw prompt, params, result, exception text or account identity is exported.
    """
    from sqlalchemy import func

    from app.build_identity import verified_source_sha
    from app.db.models.agent import AgentRunRecord as Record
    from app.db.models.agent import AgentTaskExecutionRecord as Execution
    from app.domain.shared_services.ssot import WO_STATES, derive_wo_id, upsert_candidate
    from app.infrastructure.observability.metrics import (
        observe_diagnostic_fault,
        observe_diagnostic_scan,
        set_diagnostic_findings,
    )

    if not isinstance(repository, SQLAlchemyAgentRunRepository) or stopped():
        return 0
    current = time.time() if now is None else float(now)
    cutoff = (datetime.fromtimestamp(current, UTC) - timedelta(days=1)).isoformat()
    attempted = 0
    failed = False
    batch_limit = max(1, min(int(limit), 200))
    try:
        try:
            observer_sha = verified_source_sha()
        except ValueError:
            observer_sha = None
        # A single read transaction freezes each run and its paired queue row.
        # The upper bound keeps new arrivals from making a sweep unfinishable.
        with repository.transaction(read_only=True) as db:
            if "upper" not in cursor:
                upper = db.query(func.max(Record.run_id)).filter(_eligible(Record, cutoff)).scalar()
                cursor.update(upper=upper or "", after="", counts={})
            records = (
                db.query(Record, Execution)
                .outerjoin(Execution, Execution.run_id == Record.run_id)
                .filter(
                    _eligible(Record, cutoff),
                    Record.run_id > cursor["after"],
                    Record.run_id <= cursor["upper"],
                )
                .order_by(Record.run_id)
                .limit(batch_limit)
                .all()
            )
            # Read-only sessions roll back on exit; detach queue snapshots first.
            from app.application.agent_orchestrator.task_execution_sql_repository import (
                SQLAlchemyTaskExecutionRepository,
            )

            rows = []
            for record, queue in records:
                try:
                    run = repository._record_to_run(record)
                    execution = (
                        SQLAlchemyTaskExecutionRepository._to_model(queue) if queue else None
                    )
                except BOUNDARY_ERRORS:
                    # A malformed historic row is evidence unavailable, not a
                    # reason to starve every later run in the same scan batch.
                    run, execution = None, None
                rows.append(
                    (
                        run,
                        execution,
                        record.run_id,
                        hashlib.sha256(record.payload_json.encode()).hexdigest(),
                    )
                )
            child_scopes: dict[str, tuple[Any, ...] | None] = {}
            child_ids = sorted(
                {identity for run, *_ in rows if run is not None for identity in _child_refs(run)}
            )
            for offset in range(0, len(child_ids), 200):
                for child in db.query(Record).filter(
                    Record.run_id.in_(child_ids[offset : offset + 200])
                ):
                    child_scopes[child.run_id] = None
                    try:
                        child_run = repository._record_to_run(child)
                        if child_run is None:
                            cursor["unreadable"] = True
                        else:
                            child_scopes[child.run_id] = (
                                *_scope(child_run),
                                _dict(child_run.metadata.get("runtime_context")).get(
                                    "parent_run_id"
                                ),
                                _dict(child_run.metadata.get("task_context")).get("task_id"),
                            )
                    except BOUNDARY_ERRORS:
                        cursor["unreadable"] = True
        failed = bool(cursor.get("unreadable"))
        publications = []
        consumed = 0
        for run, execution, identity, payload_sha in rows:
            if stopped():
                break
            consumed += 1
            cursor["after"] = identity
            if run is None:
                failed = True
                cursor["unreadable"] = True
                continue
            try:
                finding = diagnose_run(
                    run,
                    execution,
                    now=current,
                    stale_after_seconds=stale_after_seconds,
                    missing_child_refs=tuple(
                        sorted(
                            identity
                            for identity, expected in _child_refs(run).items()
                            if identity not in child_scopes
                            or child_scopes[identity] is not None
                            and child_scopes[identity] != expected
                        )
                    ),
                )
            except BOUNDARY_ERRORS:
                failed = cursor["unreadable"] = True
                continue
            if finding is None:
                continue
            label = (finding["layer"], finding["kind"])
            cursor["counts"][label] = cursor["counts"].get(label, 0) + 1
            publications.append((run, execution, finding, payload_sha))
            if len(publications) >= 10:
                break  # Bound work-order I/O as well as SQL reads.
        complete = consumed == len(rows) and (
            len(rows) < batch_limit or cursor["after"] == cursor["upper"]
        )
        if complete and not stopped():
            if not cursor.get("unreadable"):
                set_diagnostic_findings(cursor["counts"], observed_at=current)
            cursor.clear()
        # Freeze the observation before calling the possibly slow work-order
        # service. Publication failures do not make a completed SQL read stale.
        for run, execution, finding, payload_sha in publications:
            if stopped():
                break
            attempted += 1
            try:
                evidence = _evidence(
                    run,
                    execution,
                    finding,
                    now=current,
                    observer_sha=observer_sha,
                    payload_sha=payload_sha,
                    stale_after_seconds=stale_after_seconds,
                    missing_child_refs=finding.get("missing_child_refs", ()),
                )
                task = _dict(run.metadata.get("task_context"))
                runtime = _dict(run.metadata.get("xiaox_runtime"))
                key = "agent-diagnostic:v1:" + _digest(
                    (
                        tenant_id_of_run(run),
                        run.user_id,
                        mod_id_of_run(run),
                        run.run_id,
                        task.get("attempt", 1),
                        runtime.get("generation", 0),
                        finding["layer"],
                        finding["kind"],
                    )
                )
                receipt = upsert_candidate(
                    source="agent_diagnostics",
                    dedup_key=key,
                    reason="health_check_failed",
                    context={"diagnostic": evidence},
                    evidence_ref={
                        "kind": "agent_diagnostic_classification_snapshot",
                        "scope": "diagnostic_classification",
                        "sha256": _digest(evidence),
                        "snapshot_sha256": evidence["reproduction"]["sha256"],
                        "source_payload_retained": False,
                        "run_id": evidence["run_id"],
                        "source_payload_sha256": payload_sha,
                    },
                )
                if receipt.get("status") not in WO_STATES or receipt.get("wo_id") != derive_wo_id(
                    key
                ):
                    failed = True
                elif receipt.get("created"):
                    observe_diagnostic_fault(layer=finding["layer"], kind=finding["kind"])
                    # Only on a newly persisted diagnostic candidate. The
                    # original continuation observer still handles every
                    # verified receipt and any missed/failed wake attempt.
                    from app.application.agent_orchestrator.supervisor_resume import (
                        recover_stalled_employee_parent,
                    )

                    recover_stalled_employee_parent(
                        repository, run, execution, now=current,
                        stale_after_seconds=stale_after_seconds, stopped=stopped,
                    )
            except BOUNDARY_ERRORS:
                # Plugin/SSOT boundary: a broken diagnostic must not interfere
                # with lease renewal, receipt recovery or business retries.
                failed = True
                logger.warning("agent diagnostic candidate unavailable")
        observe_diagnostic_scan(outcome="error" if failed else "ok")
    except BOUNDARY_ERRORS:
        # This is the autonomous observation boundary, not a new task executor.
        # Do not log raw DB/plugin exceptions which may contain user data.
        logger.warning("agent diagnostic scan unavailable")
        observe_diagnostic_scan(outcome="error")
    return attempted
