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


def _record(run: AgentRun, tool_call: ToolCall, usage_key: str) -> dict[str, Any]:
    from app.infrastructure.billing.model_usage import record_tool_usage

    return record_tool_usage(
        run_id=run.run_id,
        user_id=run.user_id,
        call_id=tool_call.call_id, tool_id=tool_call.tool_id, action=tool_call.action,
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


def _refund(usage_key: str, reason: str) -> dict[str, Any]:
    from app.infrastructure.billing.model_usage import refund_tool_usage

    return refund_tool_usage(usage_key=usage_key, refund_key=f"{usage_key}:refund", reason=reason)


class RunUsageLedger:
    def __init__(self, dependencies: RuntimeDependencies) -> None:
        self.dependencies = dependencies

    def record_tool_usage_entry(self, run: AgentRun, tool_call: ToolCall) -> bool:
        return xcagi_core.settle_tool_debit(
            run, tool_call, _usage_key(run, tool_call), _record, TenantBudgetExceeded, RECOVERABLE_ERRORS
        )

    @staticmethod
    def record_tool_usage_refund(run: AgentRun, tool_call: ToolCall, *, reason: str) -> None:
        xcagi_core.settle_tool_refund(run, tool_call, reason, _refund, RECOVERABLE_ERRORS)

    def step_cost_units(self, step: AgentStep) -> int:
        spec = self.dependencies.action_spec(step.tool_id, step.action)
        try:
            return int(getattr(spec, "cost_units", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def refresh_run_cost_metadata(self, run: AgentRun) -> None:
        xcagi_core.refresh_tool_totals(run)
        self.dependencies.refresh_budget(run)

    def refresh_llm_metadata(self, run: AgentRun) -> None:
        refresh_llm_totals(run)
        self.refresh_run_cost_metadata(run)

    @staticmethod
    def append_llm_summary_to_final_output(run: AgentRun) -> None:
        final_output = dict(run.final_output or {})
        if run.llm_calls:
            project_llm_totals(run, final_output)
        xcagi_core.project_tool_totals(run.metadata, final_output)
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
