"""Persist authenticated observations without entering the tool execution path."""

from __future__ import annotations

from itertools import islice
from typing import Any

from xcagi_core import OBSERVED_CONTEXT_KEYS, step_disposition

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall, utc_now_iso
from app.application.agent_orchestrator.run_repository import get_agent_run_repository
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.domain.task_lifecycle.results import normalize_execution_result

_MAX_TEXT = 4000
_MAX_ITEMS = 40


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    if depth >= 4:
        return str(value)[:_MAX_TEXT]
    if isinstance(value, str):
        return value[:_MAX_TEXT]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_safe_value(item, depth=depth + 1) for item in value[:_MAX_ITEMS]]
    if isinstance(value, dict):
        return {
            str(key)[:160]: _safe_value(child, depth=depth + 1)
            for key, child in islice(value.items(), _MAX_ITEMS)
        }
    return str(value)[:_MAX_TEXT]


def create_observed_tool_trace_run(
    *,
    spec: ToolActionSpecV2,
    user_id: str,
    message: str,
    params: dict[str, Any],
    output: dict[str, Any],
    response: str = "",
    runtime_context: dict[str, Any] | None = None,
    source: str = "desktop_fast_path",
) -> AgentRun:
    """Record one already-completed tool call; this function never executes a tool."""
    from app.application.agent_orchestrator.step_execution import step_identity
    from app.application.network_stability import emit_current_lane

    emit_current_lane("tool")
    safe_params = _safe_value(params)
    # Classify before the bounded observation view drops deep or late fields.
    projected = normalize_execution_result(output)
    reconcile = projected.get("reconciliation_required") is True
    safe_output = _safe_value(projected)
    assert isinstance(safe_params, dict)
    assert isinstance(safe_output, dict)
    succeeded = projected.get("success") is True
    safe_output["success"] = succeeded
    if reconcile:
        safe_output.update(outcome="unknown", retryable=False, reconciliation_required=True)
    _, call_status, step_status = step_disposition(reconcile, succeeded, False, "", False)
    cost = int(spec.cost_units or 0)
    finished_at = utc_now_iso()
    context = runtime_context or {}
    runtime = {
        key: str(context.get(key) or "").strip()[:1024]
        for key in OBSERVED_CONTEXT_KEYS
        if context.get(key)
    }
    runtime.update(
        local_user_id=user_id,
        actor_id=user_id,
        trace_mode="desktop_observed_tool",
        observation_trust="authenticated_client",
    )
    run = AgentRun(
        user_id=user_id,
        message=str(message or "")[:_MAX_TEXT],
        status="blocked" if reconcile else step_status,
        intent=f"{spec.tool_id}_{spec.action}",
        metadata={
            "channel": "desktop_observed_tool",
            "source": str(source or "desktop_fast_path")[:160],
            "trace_mode": "desktop_observed_tool",
            "runtime_context": runtime,
            "tool_call_count": 1,
            "cost_units_total": cost,
            "non_retryable": True,
        },
    )
    apply_task_context(run, runtime)
    step = AgentStep(
        node_id=f"observed_{spec.tool_id}_{spec.action}".replace(".", "_"),
        tool_id=spec.tool_id,
        action=spec.action,
        params=safe_params,
        output=safe_output,
        finished_at=finished_at,
        risk=spec.risk,
        idempotent=spec.idempotent,
        description="桌面快速路径已执行工具调用",
        status=step_status,
    )
    identity: dict[str, Any] = step_identity(step)
    call = ToolCall(
        **identity,
        params=step.params,
        output=step.output,
        finished_at=step.finished_at,
        status=call_status,
        cost_units=cost,
        permission=spec.receipt_permission,
        metadata={"observed": True, "risk": spec.risk, "idempotent": spec.idempotent},
    )
    if call.permission != spec.permission:
        call.metadata["authorization_permission"] = spec.permission
    run.steps.append(step)
    run.tool_calls.append(call)
    if not succeeded:
        run.error = step.error = call.error = str(
            projected.get("message") or "工具观察未提供成功回执"
        )[:_MAX_TEXT]
    if reconcile:
        run.metadata["recovery"] = {
            "state": "manual_reconciliation_required",
            "step_ids": [step.step_id],
            "error_code": "tool_outcome_unknown",
        }
    run.final_output = {
        "response": str(response or "")[:_MAX_TEXT] if succeeded else run.error,
        "node_outputs": {step.node_id: safe_output},
        "tool_calls": [call.to_dict()],
        "cost_units_total": cost,
    }
    run.add_event(
        "run.created",
        "桌面工具观察已进入 AgentRun 追踪",
        {"source": run.metadata["source"], "observed": True},
    )
    run.add_event(
        f"tool.{call_status}",
        f"记录桌面工具 {spec.tool_id}.{spec.action}",
        {"step_id": step.step_id, "call_id": call.call_id, "observed": True},
    )
    run.add_event(
        f"run.{run.status}",
        "桌面工具调用追踪完成" if succeeded else run.error,
        {"observed": True},
    )
    return get_agent_run_repository().save(run)


__all__ = ["create_observed_tool_trace_run"]
