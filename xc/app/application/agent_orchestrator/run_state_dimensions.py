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
    raw_execution,
    run_approval_status,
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
    snapshot = copy.deepcopy(run.to_dict())
    for key in (*STATE_DIMENSION_FIELDS, "updated_at"):
        snapshot.pop(key)
    return snapshot


def valid_stream_interruption_update(run: AgentRun, previous: AgentRun) -> bool:
    """The CAS seam may add an observation marker, never rewrite execution facts."""
    before, after = _run_evidence_snapshot(previous), _run_evidence_snapshot(run)
    if previous.status not in {"queued", "planning", "running", "retrying", "blocked", "cancelled", "paused"}:
        return False
    if previous.status == "blocked" and not previous.metadata.get("stream_interruption"):
        return False
    if run.status not in {"running", "blocked", "cancelled", "paused"}:
        return False
    state = run.metadata.get("stream_interruption")
    if not isinstance(state, dict) or state.get("replay_allowed") is not False:
        return False
    if (
        state.get("business_outcome") != "unknown"
        or run.final_output.get("stream_interruption") != state
    ):
        return False
    if run.status in {"cancelled", "paused"} and (
        (previous.metadata.get("control") or {}).get("state") != run.status
        or previous.status != run.status
    ):
        return False
    if run.status not in {"cancelled", "paused"} and (run.status == "running") != bool(
        state.get("worker_pending")
    ):
        return False
    recovery = _mapping(previous.metadata.get("recovery"))
    if run.metadata.get("non_retryable") is not True or run.metadata.get("recovery") != {
        **recovery,
        "state": "manual_reconciliation_required",
        "stream_interruption": state,
    }:
        return False
    for snapshot in (before, after):
        snapshot["metadata"] = {
            k: v for k, v in snapshot["metadata"].items()
            if k not in {"non_retryable", "recovery", "stream_interruption"}
        }
        snapshot["final_output"] = {
            k: v for k, v in snapshot["final_output"].items() if k != "stream_interruption"
        }
        snapshot.pop("status")
    return _only_appended_event(before, after, "run.observation_interrupted")


def _only_appended_event(before: dict, after: dict, event_type: str) -> bool:
    prior, events = before.pop("events"), after.pop("events")
    return (
        len(events) == len(prior) + 1 and events[:-1] == prior
        and events[-1].get("event_type") == event_type and before == after
    )


def control_command_matches(run: AgentRun, previous: AgentRun, command: Any) -> bool:
    control = _mapping(run.metadata.get("control"))
    if command is None:
        # Retained paused rows can predate durable commands.
        return run is previous and run.status == "paused" and not control.get("command_id")
    return (
        command.command_id == control.get("command_id")
        and command.action == ("cancel" if run.status == "cancelled" else "pause")
        and command.status in {"requested", "applied"}
    )


def valid_control_update(run: AgentRun, previous: AgentRun) -> bool:
    """Accept precisely the lifecycle's pause/cancel delta, including its replay gate."""
    from app.application.agent_orchestrator.run_lifecycle import RunLifecycleMixin

    control = _mapping(run.metadata.get("control"))
    if run is previous and run.status == "paused":
        return not control or control.get("state") == "paused"
    if run.status not in {"paused", "cancelled"} or control.get("state") != run.status:
        return False
    expected = copy.deepcopy(previous)
    RunLifecycleMixin._mark_controlled(
        expected,
        "pause" if run.status == "paused" else "cancel",
        requested_by=control.get("requested_by", ""),
        command_id=control.get("command_id", ""),
    )
    if run.status == "paused":
        expected.metadata["control"]["resume_status"] = (
            previous.status
            if previous.status
            in {"waiting_user", "waiting_approval", "waiting_input", "waiting_auth"}
            else "running"
        )
    before, after = _run_evidence_snapshot(expected), _run_evidence_snapshot(run)
    events = after.pop("events")
    before.pop("events")
    original = [event.to_dict() for event in previous.events]
    if events[: len(original)] != original or any(
        event.get("event_type") not in {"run.paused", "run.cancelled"}
        for event in events[len(original) :]
    ):
        return False
    return before == after


def valid_stream_tool_audit_update(run: AgentRun, previous: AgentRun) -> bool:
    before, after = _run_evidence_snapshot(previous), _run_evidence_snapshot(run)
    old = before["metadata"].pop("stream_tool_audit", [])
    new = after["metadata"].pop("stream_tool_audit", [])
    if len(new) != len(old) + 1 or new[:-1] != old:
        return False
    return _only_appended_event(before, after, "tool.receipt_observed")


def preserve_phase_evidence(run: Any, previous: Any, *, cas: bool) -> None:
    """A delayed ordinary save cannot replace another phase's committed facts.

    Runtime/goal/delivery writers already use the existing whole-run SQL CAS.
    Execution and approval retain their original receipt-specific write paths.
    """
    prior, target = previous.metadata, run.metadata
    for key in (
        "trace_quality_contract",
        "decomposition_quality_contract",
        "runtime_decomposition_policy",
        "runtime_decomposition_policy_digest",
        "_xiaox_developer_instructions",
        "runtime_developer_instruction_digest",
        "runtime_replanning_strategy_digest",
        "runtime_planning_source_sha",
    ):
        if key in prior:
            if key in target and target[key] != prior[key]:
                raise ValueError("frozen quality contract cannot change")
            target[key] = copy.deepcopy(prior[key])
    original = prior.get("runtime_goal_contract")
    if original is not None:
        current = target.get("runtime_goal_contract", original)
        if cas and current != original:
            if original.get("obligations") is not None or current.get("obligations") is None:
                raise ValueError("original goal contract cannot change")
            from app.application.agent_runtime.goal_admission import require_goal_inventory

            require_goal_inventory(run)
        elif not cas:
            for key in ("runtime_goal_contract", "runtime_goal_digest", "runtime_goal_inventory_task"):
                if key in prior:
                    target[key] = copy.deepcopy(prior[key])
                else:
                    target.pop(key, None)
    old_inventory = prior.get("runtime_goal_inventory_task")
    if cas and old_inventory:
        new_inventory = target.get("runtime_goal_inventory_task")
        if not isinstance(new_inventory, dict) or any(
            new_inventory.get(key) != old_inventory.get(key)
            for key in ("version", "job_id", "goal_digest", "input_digest", "answers")
        ):
            raise ValueError("original goal inventory input cannot change")
        if old_inventory.get("state") == "frozen" and any(
            new_inventory.get(key) != old_inventory.get(key)
            for key in ("state", "phase", "request", "request_digest", "inventory_digest")
        ):
            raise ValueError("frozen goal inventory cannot change")
    for key in ("decomposition_plan_history", "decomposition_sdk_plan_history"):
        old = prior.get(key, [])
        new = target.get(key, [])
        if not isinstance(old, list) or not isinstance(new, list):
            raise ValueError("decomposition evidence history must be a list")
        common = min(len(old), len(new))
        if old[:common] != new[:common]:
            raise ValueError("committed decomposition evidence cannot change")
        if old or new:
            # Late writers may have an old prefix, never permission to erase it.
            target[key] = copy.deepcopy(new if len(new) >= len(old) else old)
    if not cas:
        for key in (
            "xiaox_runtime",
            "runtime_requests",
            "runtime_current_request_key",
            "runtime_goal_verification_task",
            "runtime_goal_verification",
            "delivery_receipts",
            "delivery_acceptances",
        ):
            if key in prior:
                target[key] = copy.deepcopy(prior[key])
            elif key == "runtime_current_request_key":
                target.pop(key, None)
        if "xiaox_result" in previous.final_output:
            run.final_output["xiaox_result"] = copy.deepcopy(previous.final_output["xiaox_result"])
        for key in ("approval_receipt", "approval_decision", "approval_timeout"):
            if key in prior and key not in target:
                target[key] = copy.deepcopy(prior[key])
        if "delivery_receipts" in prior:
            return  # Already restored the committed copy. Only CAS can replace it.
    receipts = copy.deepcopy(_mapping(prior.get("delivery_receipts")))
    identity = ("result_digest", "run_id", "turn_id", "scope")
    for key, receipt in _mapping(target.get("delivery_receipts")).items():
        old, new = _mapping(receipts.get(key)), _mapping(receipt)
        if delivered_receipt(old) and all(old.get(k) == new.get(k) for k in identity):
            continue
        receipts[key] = copy.deepcopy(receipt)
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
