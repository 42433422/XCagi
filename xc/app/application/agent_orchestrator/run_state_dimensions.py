"""Independent phase facts projected from the existing, durable run evidence.

``status`` still owns lifecycle scheduling. These public fields do not authorize
execution, approval, replay or delivery; no caller-supplied phase value is trusted.
In particular, an executor receipt is not an independent business verification,
and a publishable result is not a delivery acknowledgement.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from xcagi_core import (
    clone_contract,
    matches_control,
    raw_execution,
    restore_phase_evidence,
    run_approval_status,
    run_evidence_delta,
    run_execution,
    run_input_reason,
    run_projection,
)

from app.application.agent_orchestrator.run_audit_scope import _step_results
from app.application.agent_orchestrator.run_model_support import read_result_history
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers
from app.domain.task_lifecycle.chat_delivery_receipt import delivered_receipt
from app.domain.task_lifecycle.results import (
    STATE_DIMENSION_FIELDS as STATE_DIMENSION_FIELDS,
)
from app.domain.task_lifecycle.results import (
    STATE_DIMENSION_PROTOCOL,
    StepOutputs,
    execution_result_envelopes,
)

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun


def assert_no_active_success(run: AgentRun) -> None:
    """A successful run cannot retain an unsettled local execution attempt.

    A remote child task may continue after its parent's admission receipt;
    that is a separate run. Superseded plan steps remain historical evidence,
    but an actual open tool call still needs settlement before success.
    """
    from app.application.agent_orchestrator.run_models import active_plan_steps
    from app.domain.task_lifecycle.adapters import SUCCEEDED_STATES, LegacyTransitionError

    if run.status not in SUCCEEDED_STATES:
        return
    active_steps = active_plan_steps(run, include_compensations=True)
    local_calls = (
        call
        for call in run.tool_calls
        if (call.metadata or {}).get("source") not in {"xiaox_child_receipt", "codex_child_receipt"}
    )
    if any(step.status in {"running", "retrying"} for step in active_steps) or any(
        call.status == "running" for call in local_calls
    ):
        raise LegacyTransitionError("成功终态不能包含仍在执行的步骤或工具调用")


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _run_evidence_snapshot(run: AgentRun) -> dict:
    """Specialized CAS validates source facts, excluding their derived views."""
    from app.application.agent_orchestrator.run_models import _AGENTRUN, AgentRun

    # The durable read set excludes approval, execution, verification and delivery.
    # Avoid deriving all four only to discard them. Mods own their public projection.
    if type(run) is AgentRun:
        snapshot = {**run._identity(), "state_protocol": STATE_DIMENSION_PROTOCOL, **_AGENTRUN.dump(run)}
    else:
        snapshot = run.to_dict()
        for key in STATE_DIMENSION_FIELDS:
            snapshot.pop(key)
    snapshot.pop("updated_at")
    return snapshot


def valid_stream_interruption_update(run: AgentRun, previous: AgentRun) -> bool:
    return run_evidence_delta(_run_evidence_snapshot(previous), _run_evidence_snapshot(run), "interruption")


def control_command_matches(run: AgentRun, previous: AgentRun, command: Any) -> bool:
    control = _mapping(run.metadata.get("control"))
    if command is None:
        # Retained paused rows can predate durable commands.
        return run is previous and run.status == "paused" and not control.get("command_id")
    action = "cancel" if run.status == "cancelled" else "pause"
    return command.command_id == control.get("command_id") and bool(matches_control(command, action))


def valid_control_update(run: AgentRun, previous: AgentRun) -> bool:
    """Accept precisely the lifecycle's pause/cancel delta, including its replay gate."""
    from app.application.agent_orchestrator.run_lifecycle import RunLifecycleMixin

    control = _mapping(run.metadata.get("control"))
    if run is previous and run.status == "paused":
        return not control or control.get("state") == "paused"
    if run.status not in {"paused", "cancelled"} or control.get("state") != run.status:
        return False
    # project_run_control only reads history and appends to its own list.
    # Keep Mod-specific copying rules for custom runs and event containers.
    from app.application.agent_orchestrator.run_models import AgentRun

    history = previous.events
    memo = {id(history): history.copy()} if type(previous) is AgentRun and type(history) is list else {}
    expected = copy.deepcopy(previous, memo)
    RunLifecycleMixin._mark_controlled(
        expected,
        "pause" if run.status == "paused" else "cancel",
        requested_by=control.get("requested_by", ""),
        command_id=control.get("command_id", ""),
    )
    return run_evidence_delta(
        _run_evidence_snapshot(expected), _run_evidence_snapshot(run), "control", len(previous.events)
    )


def valid_stream_tool_audit_update(run: AgentRun, previous: AgentRun) -> bool:
    return run_evidence_delta(_run_evidence_snapshot(previous), _run_evidence_snapshot(run), "audit")


def preserve_phase_evidence(run: Any, previous: Any, *, cas: bool) -> None:
    """A delayed ordinary save cannot replace another phase's committed facts.

    Runtime/goal/delivery writers already use the existing whole-run SQL CAS.
    Execution and approval retain their original receipt-specific write paths.
    """
    prior, target = previous.metadata, run.metadata

    def require_inventory():
        from app.application.agent_runtime.goal_admission import require_goal_inventory

        require_goal_inventory(run)

    restore_phase_evidence(prior, target, cas, require_inventory)
    if not cas:
        if "xiaox_result" in previous.final_output:
            run.final_output["xiaox_result"] = clone_contract(previous.final_output["xiaox_result"])
        for key in ("approval_receipt", "approval_decision", "approval_timeout"):
            if key in prior and key not in target:
                target[key] = clone_contract(prior[key])
        if "delivery_receipts" in prior:
            return  # Already restored the committed copy. Only CAS can replace it.
    receipts = clone_contract(_mapping(prior.get("delivery_receipts")))
    identity = ("result_digest", "run_id", "turn_id", "scope")
    for key, receipt in _mapping(target.get("delivery_receipts")).items():
        old, new = _mapping(receipts.get(key)), _mapping(receipt)
        if delivered_receipt(old) and all(old.get(k) == new.get(k) for k in identity):
            continue
        receipts[key] = clone_contract(receipt)
    if receipts:
        target["delivery_receipts"] = receipts


def _child_receipts(run: Any) -> list[dict[str, Any]]:
    calls = _mapping(_mapping(run.metadata.get("xiaox_runtime")).get("calls"))
    if calls:
        return [
            {"call_id": key, **value} for key, value in calls.items() if isinstance(value, dict)
        ]
    rows = _mapping(run.final_output.get("xiaox_result")).get("business_receipts")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _raw_execution(output: dict[str, Any], *, running: bool = False) -> str:
    """Inspect the original executor envelope, excluding verifier verdicts."""
    return raw_execution(output, StepOutputs, running)


def _waiting_outputs(run: Any):
    yield _step_results(run)
    yield _mapping(run.final_output.get("xiaox_result"))
    yield from (step.output for step in run.steps if step.status == "waiting_user")


def _input_reason(run: Any, children: list[dict[str, Any]], *, check_auth: bool) -> str:
    return run_input_reason(
        run, children, _waiting_outputs(run), execution_result_envelopes, check_auth
    )


def run_requires_input(run: Any) -> bool:
    """Generic waits and authorization prompts do not imply missing user input."""
    return run.status == "waiting_input" or (
        run.status == "waiting_user" and bool(_input_reason(run, _child_receipts(run), check_auth=False))
    )


def _wait_reason(run: AgentRun) -> str:
    if run.status != "waiting_user":
        return ""
    children = _child_receipts(run)
    if _approval_status(run, children) == "pending":
        return "approval"
    return _input_reason(run, children, check_auth=True)


def _requested_step_approval(run: Any, step: Any, evidence: str) -> bool:
    if evidence == "preview":
        from app.application.agent_orchestrator.result_verification import (
            latest_step_call,
            preview_continuation_params,
        )

        call = latest_step_call(run, step)
        return (
            call is not None and step.output == call.output
            and step.params == preview_continuation_params(run, step, call)
        )
    for event in run.events:
        data = event.data
        if event.run_id != run.run_id or data.get("step_id") != step.step_id:
            continue
        if event.event_type in {"task.approval_required", "approval.requested"}:
            return True
        if (
            event.event_type == "step.waiting_user"
            and not data.get("reason")
            and (data.get("tool_id"), data.get("action"), data.get("risk"))
            == (step.tool_id, step.action, step.risk)
            and data.get("idempotent") is step.idempotent
        ):
            return True
    return step.risk == "high" or evidence == "pending"


def _approval_status(run: Any, children: list[dict[str, Any]]) -> str:
    return run_approval_status(
        run, children, execution_result_envelopes, _requested_step_approval, canonical_digest
    )


def _goal_verified(run, children, job, report):
    from app.domain.task_lifecycle.agent_runtime_contract import goal_report_coverage
    from app.domain.task_lifecycle.agent_runtime_results import hierarchy_report_verified

    result = _mapping(run.final_output.get("xiaox_result"))
    output = str(job.get("output") or result.get("goal_response") or "")
    coverage = goal_report_coverage(
        run.metadata.get("runtime_goal_contract"), children, output, goal_answers(run), report
    )
    return coverage["completed"] and hierarchy_report_verified(run.metadata, children, report)


def _step_verification(run):
    from app.application.agent_orchestrator.result_verification import summarize_verification

    return summarize_verification(run)


def run_state_dimensions(run: Any) -> dict[str, str]:
    """Pure, repeatable snapshot; serialized phase assertions are never inputs."""
    children = _child_receipts(run)
    approval = _approval_status(run, children)
    if read_result_history(run) is None:
        execution, verification, delivered = "unknown", "inconclusive", "withheld"
    else:
        from app.application.ai_chat.queued_chat_delivery import queued_delivery_status

        execution = run_execution(run, children, StepOutputs)
        verification, delivered = run_projection(
            run, children, execution, _goal_verified, _step_verification, queued_delivery_status
        )
    return {
        "state_protocol": STATE_DIMENSION_PROTOCOL,
        **dict(zip(STATE_DIMENSION_FIELDS, (execution, approval, verification, delivered))),
    }
