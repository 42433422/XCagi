"""Tool/model charges, compensation and run usage summaries.

This component owns no execution or planner state. Its only mutable inputs are
explicit AgentRun/ToolCall records, so accounting can be exercised independently.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import xcagi_core

from app.application.agent_orchestrator.run_model_support import (
    project_llm_totals,
    refresh_llm_totals,
)
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    AgentStep,
    ToolCall,
    same_run_snapshot,
)
from app.application.agent_orchestrator.runtime_dependencies import RuntimeDependencies
from app.application.agent_orchestrator.task_models import usage_scope_of_run
from app.infrastructure.billing.tenant_budget import TenantBudgetExceeded
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _usage_key(run: AgentRun, call: ToolCall) -> str:
    return f"{run.run_id}:{call.call_id}:tool_call"


def _call_fields(call: ToolCall) -> dict[str, Any]:
    return {"call_id": call.call_id, "tool_id": call.tool_id, "action": call.action}


def _receipt(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class RunUsageLedger:
    def __init__(self, dependencies: RuntimeDependencies) -> None:
        self.dependencies = dependencies

    def record_tool_usage_entry(self, run: AgentRun, tool_call: ToolCall) -> bool:
        if tool_call.cost_units <= 0:
            tool_call.metadata["usage_ledger"] = {"status": "not_required", "cost_units": 0}
            return True
        usage_key = _usage_key(run, tool_call)
        previous = _receipt(tool_call.metadata.get("usage_ledger"))
        counted = (
            previous.get("usage_key") == usage_key
            and (previous.get("status") == "recorded" or previous.get("counted") is True)
        )
        # Metadata is a projection, not permission to execute. The original
        # ledger key is idempotent even if a prior attempt lost its response.
        try:
            from app.infrastructure.billing.model_usage import record_tool_usage

            entry = record_tool_usage(
                run_id=run.run_id,
                user_id=run.user_id,
                **_call_fields(tool_call),
                permission=tool_call.permission,
                status="pre_execution",
                cost_units=tool_call.cost_units,
                source="agent_orchestrator.tool_call",
                usage_key=usage_key,
                metadata={
                    "usage_scope": usage_scope_of_run(run),
                    "step_id": tool_call.step_id,
                    "node_id": tool_call.node_id,
                    **{k: tool_call.metadata.get(k) for k in ("attempt_count", "risk", "idempotent")},
                },
            )
        except TenantBudgetExceeded as exc:
            tool_call.metadata.update(
                billing_status="tenant_budget_exceeded",
                usage_ledger={"status": "denied", "usage_key": usage_key},
            )
            allowed, stop, event = False, True, "billing.tenant_budget_exceeded"
            message = error = str(exc)
            payload: dict[str, Any] = {"call_id": tool_call.call_id}
        except RECOVERABLE_ERRORS as exc:
            tool_call.metadata.update(
                usage_ledger={"status": "failed", "usage_key": usage_key, "counted": counted},
                billing_status="ledger_write_failed",
            )
            run.metadata["tool_usage_ledger_status"] = "failed"
            allowed, stop, event = False, True, "billing.record_failed"
            message, error = "工具调用用量账本写入失败", "AI tool usage ledger unavailable"
            payload = {**_call_fields(tool_call), "cost_units": tool_call.cost_units, "error": str(exc)}
        else:
            allowed, stop, event, message, payload = xcagi_core.tool_debit(
                run.metadata, tool_call.metadata, entry, counted, str(entry.get("billing_status") or "")
            )
            payload.update(_call_fields(tool_call))
            error = message
        if not allowed:
            run.status = "failed"
            run.error = error
            if stop:
                run.metadata["non_retryable"] = True
        run.add_event(event, message, payload)
        return allowed

    @staticmethod
    def record_tool_usage_refund(run: AgentRun, tool_call: ToolCall, *, reason: str) -> None:
        ledger = _receipt(tool_call.metadata.get("usage_ledger"))
        usage_key = str(ledger.get("usage_key") or "")
        previous = _receipt(tool_call.metadata.get("wallet_refund"))
        previous_status = str(previous.get("status") or "")
        if not usage_key or previous_status in {"refunded", "not_charged", "audit_only", "not_required"}:
            return
        try:
            from app.infrastructure.billing.model_usage import refund_tool_usage

            entry = refund_tool_usage(
                usage_key=usage_key, refund_key=f"{usage_key}:refund", reason=reason
            )
        except RECOVERABLE_ERRORS as exc:
            if previous_status in {"failed", "refund_pending", "debit_pending"}:
                return
            tool_call.metadata["wallet_refund"] = {"status": "failed", "message": str(exc)}
            run.metadata["tool_usage_refund_status"] = "failed"
            run.add_event(
                "billing.refund_failed",
                "工具调用失败补偿记录失败",
                {**_call_fields(tool_call), "usage_key": usage_key, "error": str(exc)},
            )
            return
        refund = _receipt(entry.get("refund")) or {"status": str(entry.get("refund_status") or "failed")}
        if refund == previous:
            return
        tool_call.metadata["wallet_refund"] = refund
        status = str(refund.get("status") or "")
        event = xcagi_core.post_tool_refund(run.metadata, refund, previous_status != "refund_pending", status)
        xcagi_core.post_wallet(run.metadata, refund)
        run.add_event(event, "工具调用失败已记录补偿", {
            **_call_fields(tool_call),
            "usage_key": usage_key,
            "refund_status": status,
            "cost_units": refund.get("cost_units"),
            "wallet_refund": refund,
        })

    def step_cost_units(self, step: AgentStep) -> int:
        spec = self.dependencies.action_spec(step.tool_id, step.action)
        try:
            return int(getattr(spec, "cost_units", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def refresh_run_cost_metadata(self, run: AgentRun) -> None:
        run.metadata["tool_call_count"] = len(run.tool_calls)
        run.metadata["cost_units_total"] = sum(int(call.cost_units or 0) for call in run.tool_calls)
        xcagi_core.refresh_ai_cost(run.metadata)
        self.dependencies.refresh_budget(run)

    def refresh_llm_metadata(self, run: AgentRun) -> None:
        refresh_llm_totals(run)
        self.refresh_run_cost_metadata(run)

    @staticmethod
    def append_llm_summary_to_final_output(run: AgentRun) -> None:
        final_output = dict(run.final_output or {})
        if run.llm_calls:
            project_llm_totals(run, final_output)
        if "tool_usage_entry_count" in run.metadata:
            for key in ("tool_usage_entry_count", "tool_usage_cost_units_total", "tool_usage_ledger_status"):
                final_output[key] = run.metadata.get(key, "" if key.endswith("_status") else 0)
        if "tool_usage_refund_status" in run.metadata or "tool_usage_refund_count" in run.metadata:
            for key in ("tool_usage_refund_count", "tool_usage_refund_cost_units_total", "tool_usage_refund_status"):
                final_output[key] = run.metadata.get(key, "" if key.endswith("_status") else 0)
        final_output["ai_cost_units_total"] = run.metadata.get("ai_cost_units_total", 0)
        run.final_output = final_output

    @staticmethod
    def refresh_repair_metadata(run: AgentRun) -> None:
        run.metadata["observation_count"] = sum(len(step.observations) for step in run.steps)
        run.metadata["repair_count"] = sum(len(step.repair_history) for step in run.steps)


def reconcile_pending_tool_refunds(
    *,
    repository: Any,
    cursor: dict[str, str],
    stopped: Callable[[], bool],
    limit: int = 30,
) -> int:
    """Retry only an existing refund intent, using its original idempotency key."""
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.results import execution_result_requires_reconciliation

    if not isinstance(repository, SQLAlchemyAgentRunRepository) or stopped():
        return 0
    states = ("failed", "completed", "blocked", "cancelled", "unknown")
    limit = max(1, min(int(limit), 100))
    with repository.transaction(read_only=True) as db:
        rows = (
            db.query(AgentRunRecord.run_id)
            .filter(
                AgentRunRecord.status.in_(states),
                AgentRunRecord.run_id > cursor.get("after", ""),
                AgentRunRecord.payload_json.contains('"wallet_refund"'),
            )
            .order_by(AgentRunRecord.run_id)
            .limit(limit)
            .all()
        )
    changed = 0
    for (run_id,) in rows:
        if stopped():
            return changed
        cursor["after"] = run_id
        run = repository.get(run_id)
        if run is None or run.status not in states:
            continue
        previous = None
        for call in run.tool_calls:
            if stopped():
                break
            if (
                not xcagi_core.recoverable_tool_refund(call, _usage_key(run, call))
                or execution_result_requires_reconciliation(call.output)
            ):
                continue
            # Keep one untouched CAS snapshot, only for runs with a recoverable receipt.
            if previous is None:
                previous = copy.deepcopy(run)
            RunUsageLedger.record_tool_usage_refund(run, call, reason=call.error)
        if previous is not None and not same_run_snapshot(run, previous):
            RunUsageLedger.append_llm_summary_to_final_output(run)
            if repository.save_if_unchanged(run, previous):
                changed += 1
    if len(rows) < limit:
        cursor.pop("after", None)
    return changed
