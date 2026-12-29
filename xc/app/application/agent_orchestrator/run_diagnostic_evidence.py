"""Privacy-bounded evidence stored in the existing immutable work-order context.

The reproduction scope is the diagnostic classification, not business execution.
Only fields consumed by the existing classifier are projected into a versioned
snapshot; prompts, parameters, outputs, credentials and account names stay out.
The digest detects corruption, not authenticity: the existing SSOT owns access
and immutable incident history. Replay never loads a task or executes a tool.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import xcagi_core as core

from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.task_execution_models import AgentTaskExecution
    from app.application.agent_orchestrator.task_models import AgentTask

_PROTOCOL = "xcagi.agent-diagnostic-reproduction.v1"
_SCOPE = "diagnostic_classification"
_CONTROL_CODES = core.DIAGNOSTIC_CODES | {
    "goal_verification_required",
    "goal_verification_invalid_gap",
    "runtime_failed",
}
_KINDS = (
    core.DIAGNOSTIC_CODES
    | {f"{layer}_failed" for layer in core.DIAGNOSTIC_LAYERS}
    | {
        "lease_expired",
        "deadline_exceeded",
        "state_conflict",
    }
)
_IDENTIFIER = re.compile(r"^(?:run|task|evt|call|step|req)_[0-9a-f]{32}$")
_HASH_REFERENCE = re.compile(r"^sha256:[0-9a-f]{64}$")


def diagnostic_digest(value: Any) -> str:
    """Keep the existing work-order digest and deduplication encoding stable."""
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _reference(value: Any) -> str:
    text = str(value or "")
    if not text or _IDENTIFIER.fullmatch(text) or _HASH_REFERENCE.fullmatch(text):
        return text
    return f"sha256:{diagnostic_digest(text)}"


def _revision(value: Any) -> str | None:
    text = str(value or "")
    return text if re.fullmatch(r"[0-9a-f]{40}", text) else None


def normalize_diagnostic_timestamp(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            value = (
                parsed.replace(tzinfo=UTC).timestamp()
                if parsed.tzinfo is None
                else parsed.timestamp()
            )
        result = float(value)
        return result if math.isfinite(result) and result > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("diagnostic clock or threshold is not finite")
    return float(value)


def _enum(value: Any, allowed: frozenset[str]) -> str:
    text = str(value or "")
    return text if not text or text in allowed else "unrecognized"


def _code(value: Any) -> str:
    text = str(value or "")
    return text if not text or text in _CONTROL_CODES else "unclassified_failure"


def task_history_evidence(
    task: AgentTask, run: AgentRun, execution: AgentTaskExecution | None
) -> dict[str, Any]:
    """Describe a single original attempt without deriving a business outcome."""
    from app.application.agent_orchestrator.task_execution_models import same_execution_run

    context = _dict(run.metadata.get("task_context"))
    attempt = context.get("attempt")
    if type(attempt) is not int or attempt < 1:
        attempt = None
    item: dict[str, Any] = {
        "run_id": run.run_id,
        "attempt": attempt,
        "run_status": _enum(run.status, core.DIAGNOSTIC_STATES),
        "execution": None,
    }
    if (
        execution is None
        or not same_execution_run(run, execution)
        or (context.get("task_id"), run.user_id, tenant_id_of_run(run))
        != (task.task_id, task.user_id, task.tenant_id)
        or attempt is None
        or attempt > task.attempt
        or (run.run_id == task.active_run_id) != (attempt == task.attempt)
    ):
        return item
    code = execution.last_error_code
    item["execution"] = {
        "state": _enum(execution.state, core.DIAGNOSTIC_STATES),
        "execution_count": execution.execution_count,
        "recovery_count": execution.recovery_count,
        "heartbeat_at": execution.heartbeat_at,
        "updated_at": execution.updated_at,
        "finished_at": execution.finished_at,
        "last_error_code": code
        if code in {"needs_verification", "retries_exhausted", "approval_timeout", "input_expired"}
        else _code(code),
    }
    return item


def _model_states(runtime: dict[str, Any]) -> dict[str, Any]:
    return {
        "reconciliation_required": bool(runtime.get("model_reconciliation_required")),
        "request_states": sorted(
            {
                _enum(request.get("state"), core.DIAGNOSTIC_STATES)
                for request in _dict(runtime.get("model_requests")).values()
                if isinstance(request, dict)
            }
        ),
    }


def _inputs(run, execution, *, now, stale_after_seconds, missing_child_refs):
    metadata = run.metadata
    runtime = _dict(metadata.get("xiaox_runtime"))
    result = _dict(run.final_output.get("xiaox_result")) or run.final_output
    children = list(_dict(metadata.get("child_results")).values())
    children += list(_dict(runtime.get("calls")).values())
    checks = {
        (
            _enum(call.status, core.DIAGNOSTIC_STATES),
            _enum(_dict(call.metadata.get("verification")).get("status"), core.DIAGNOSTIC_STATES),
        )
        for call in run.tool_calls
    }
    return {
        "now": _number(now),
        "stale_after_seconds": _number(stale_after_seconds),
        "missing_child_refs": sorted({_reference(value) for value in missing_child_refs}),
        "run": {
            "status": _enum(run.status, core.DIAGNOSTIC_STATES),
            "created_at": normalize_diagnostic_timestamp(run.created_at),
            "updated_at": normalize_diagnostic_timestamp(run.updated_at),
            "failure_stage": _enum(metadata.get("runtime_failure_stage"), core.DIAGNOSTIC_STAGES),
            "failure_kind": _code(metadata.get("runtime_failure_kind")),
            "goal_error_code": _code(
                _dict(metadata.get("runtime_goal_verification")).get("error_code")
            ),
            "result": {
                "ok": bool(result.get("ok")),
                # Keep the original v1 encoding when the signal is absent.
                **(
                    {"model_reconciliation_required": True}
                    if result.get("model_reconciliation_required")
                    else {}
                ),
                "execution_state": _enum(result.get("execution_state"), core.DIAGNOSTIC_STATES),
                "exit_status": _code(result.get("exit_status")),
                "error_code": _code(result.get("error_code")),
            },
            "xiaox": {
                "coordinator_active": runtime.get("coordinator_active") is True,
                "waiting_input": bool(runtime.get("waiting_input")),
                "deadline_at": normalize_diagnostic_timestamp(runtime.get("deadline_at")),
                **_model_states(runtime),
            },
            "codex": _model_states(_dict(metadata.get("codex_runtime"))),
            "child_states": sorted(
                {
                    _enum(str(child.get("status") or child.get("state")), core.DIAGNOSTIC_STATES)
                    for child in children
                    if isinstance(child, dict)
                }
            ),
            "tool_verification_states": [
                {"status": status, "verification_status": verification}
                for status, verification in sorted(checks)
            ],
            "verification_lease_until": normalize_diagnostic_timestamp(
                _dict(metadata.get("verification_recovery")).get("lease_until")
            ),
        },
        "execution": None
        if execution is None
        else {
            "state": _enum(execution.state, core.DIAGNOSTIC_STATES),
            **{
                key: normalize_diagnostic_timestamp(getattr(execution, key, None))
                for key in ("heartbeat_at", "lease_expires_at", "available_at", "updated_at")
            },
        },
    }


def _restore(inputs):
    """Anonymous, inert views of the classifier's existing input shapes."""
    saved = inputs["run"]
    runtimes = {
        key: {
            "model_reconciliation_required": saved[key]["reconciliation_required"],
            "model_requests": {
                str(index): {"state": state}
                for index, state in enumerate(saved[key]["request_states"])
            },
        }
        for key in ("xiaox", "codex")
    }
    runtimes["xiaox"].update(
        {key: saved["xiaox"][key] for key in ("coordinator_active", "waiting_input", "deadline_at")}
    )
    run = SimpleNamespace(
        status=saved["status"],
        created_at=saved["created_at"],
        updated_at=saved["updated_at"],
        final_output=saved["result"],
        metadata={
            "xiaox_runtime": runtimes["xiaox"],
            "codex_runtime": runtimes["codex"],
            "runtime_failure_stage": saved["failure_stage"],
            "runtime_failure_kind": saved["failure_kind"],
            "runtime_goal_verification": {"error_code": saved["goal_error_code"]},
            "verification_recovery": {"lease_until": saved["verification_lease_until"]},
            "child_results": {
                str(index): {"state": state} for index, state in enumerate(saved["child_states"])
            },
        },
        tool_calls=[
            SimpleNamespace(
                status=check["status"],
                metadata={"verification": {"status": check["verification_status"]}},
            )
            for check in saved["tool_verification_states"]
        ],
    )
    execution = None if inputs["execution"] is None else SimpleNamespace(**inputs["execution"])
    return run, execution


def _finding(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if value["layer"] not in core.DIAGNOSTIC_LAYERS or value["kind"] not in _KINDS:
        raise ValueError("diagnostic finding is outside the public schema")
    safe = {
        "layer": value["layer"],
        "kind": value["kind"],
        "code": value["code"] if value["code"] in core.DIAGNOSTIC_CODES else "unclassified_failure",
    }
    if "missing_child_refs" in value:
        safe["missing_child_refs"] = sorted(
            {_reference(ref) for ref in value["missing_child_refs"]}
        )
    return safe


def build_reproduction(
    run, execution=None, *, now, stale_after_seconds=300.0, missing_child_refs=()
):
    """Freeze only the allowlisted classifier input; unknown error prose is lost."""
    from app.application.agent_orchestrator.run_diagnostics import diagnose_run

    inputs = _inputs(
        run,
        execution,
        now=now,
        stale_after_seconds=stale_after_seconds,
        missing_child_refs=missing_child_refs,
    )
    expected = _finding(
        diagnose_run(
            run,
            execution,
            now=now,
            stale_after_seconds=stale_after_seconds,
            missing_child_refs=missing_child_refs,
        )
    )
    snapshot = {"protocol": _PROTOCOL, "scope": _SCOPE, "inputs": inputs, "expected": expected}
    snapshot["sha256"] = diagnostic_digest(snapshot)
    # A new classifier dependency must be explicitly added to this projection;
    # never publish evidence which cannot reproduce the observed public result.
    replay_reproduction(snapshot)
    return snapshot


def replay_reproduction(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Verify a frozen v1 snapshot and run the existing classifier without I/O."""
    from app.application.agent_orchestrator.run_diagnostics import diagnose_run

    try:
        if (
            not isinstance(snapshot, dict)
            or set(snapshot) != {"protocol", "scope", "inputs", "expected", "sha256"}
            or snapshot["protocol"] != _PROTOCOL
            or snapshot["scope"] != _SCOPE
            or not isinstance(snapshot["sha256"], str)
        ):
            raise ValueError("unsupported diagnostic reproduction schema")
        body = {key: value for key, value in snapshot.items() if key != "sha256"}
        if not hmac.compare_digest(diagnostic_digest(body), snapshot["sha256"]):
            raise ValueError("diagnostic reproduction digest mismatch")
        inputs = snapshot["inputs"]
        run, execution = _restore(inputs)
        now = _number(inputs["now"])
        stale_after_seconds = _number(inputs["stale_after_seconds"])
        missing_child_refs = tuple(inputs["missing_child_refs"])
        options = {
            "now": now,
            "stale_after_seconds": stale_after_seconds,
            "missing_child_refs": missing_child_refs,
        }
        if diagnostic_digest(_inputs(run, execution, **options)) != diagnostic_digest(inputs):
            raise ValueError("diagnostic reproduction contains noncanonical or private fields")
        result = _finding(
            diagnose_run(
                run,
                execution,
                now=now,
                stale_after_seconds=stale_after_seconds,
                missing_child_refs=missing_child_refs,
            )
        )
        if diagnostic_digest(result) != diagnostic_digest(snapshot["expected"]):
            raise ValueError("diagnostic reproduction no longer matches its recorded finding")
        return result
    except (AttributeError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("invalid diagnostic reproduction snapshot") from exc


def diagnostic_regression_case(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Automatically turn a sanitized failure into an inert, frozen regression.

    The existing replay adapter is the runner. No file paths, command strings,
    model credentials, production tools or raw customer inputs are executable.
    This proves classifier reproducibility, never a successful business repair.
    """
    finding = replay_reproduction(snapshot)
    body = {
        "protocol": "xcagi.diagnostic-regression.v1",
        "case_id": snapshot["sha256"],
        "snapshot_sha256": snapshot["sha256"],
        "runner": "run_diagnostic_evidence.replay_reproduction",
        "execution_mode": "diagnostic_snapshot_only",
        "expected_sha256": diagnostic_digest(finding),
        "classification_replay": "PASS",
        "real_model_exam": "BLOCKED",
        "business_repair_verified": False,
        "production_side_effects_allowed": False,
    }
    return {**body, "sha256": diagnostic_digest(body)}


def build_diagnostic_evidence(
    run,
    execution,
    finding,
    *,
    now,
    observer_sha,
    payload_sha,
    stale_after_seconds=300.0,
    missing_child_refs=(),
):
    from app.application.agent_orchestrator.task_context import ensure_run_trace
    from app.application.agent_orchestrator.trace_observation import grade_trace

    context = _dict(run.metadata.get("task_context"))
    source_event = next(
        (
            event
            for event in reversed(run.events)
            if _revision(event.data.get("source_sha"))
            and event.event_type
            in {"run.started", "runtime.started", "runtime.xiaox.started", "run.observed"}
        ),
        None,
    )
    source = source_event.data["source_sha"] if source_event else None
    persistence = next(
        (event for event in reversed(run.events) if event.event_type == "run.state_changed"), None
    )
    reproduction = build_reproduction(
        run,
        execution,
        now=now,
        stale_after_seconds=stale_after_seconds,
        missing_child_refs=missing_child_refs or finding.get("missing_child_refs", ()),
    )
    if _finding(finding) != reproduction["expected"]:
        raise ValueError("diagnostic finding changed before evidence capture")
    safe = {
        "protocol": "xcagi.agent-diagnostic.v1",
        "observed_at": datetime.fromtimestamp(now, UTC).isoformat(),
        "observer_source_sha": _revision(observer_sha),
        "execution_source_sha": _revision(source),
        "execution_source_status": "recorded" if source else "unavailable",
        "execution_source_event_id": _reference(source_event.event_id) if source_event else None,
        "persistence_source_sha": _revision(persistence.data.get("source_sha"))
        if persistence
        else None,
        "run_id": _reference(run.run_id),
        "task_id": _reference(context.get("task_id") or run.run_id),
        "scope_sha256": diagnostic_digest((tenant_id_of_run(run), run.user_id, mod_id_of_run(run))),
        "trace_id": ensure_run_trace(run, live=False)["trace_id"],
        "run_status": _enum(run.status, core.DIAGNOSTIC_STATES),
        **_finding(finding),
        "reported_code_sha256": diagnostic_digest(finding["code"]),
        "source_payload_sha256": payload_sha,
        "source_payload_retained": False,
        "source_event_ids": [_reference(event.event_id) for event in run.events[-12:]],
        "missing_child_refs": [
            _reference(value) for value in finding.get("missing_child_refs", ())
        ],
        "created_at": normalize_diagnostic_timestamp(run.created_at),
        "updated_at": normalize_diagnostic_timestamp(run.updated_at),
        "execution": {
            key: normalize_diagnostic_timestamp(getattr(execution, key, None))
            for key in ("heartbeat_at", "lease_expires_at", "available_at", "updated_at")
        },
        "business_replay_allowed": False,
        "reproduction": reproduction,
        "regression_case": diagnostic_regression_case(reproduction),
        "trace_quality": grade_trace(run),
        "diagnosis": "suspected"
        if finding["kind"]
        in {
            "progress_stalled",
            "queue_overdue",
            "lease_expired",
            "deadline_exceeded",
            "child_receipt_missing",
        }
        else "reported_failure",
    }
    safe["execution"]["state"] = _enum(execution.state, core.DIAGNOSTIC_STATES) if execution is not None else None
    return safe
