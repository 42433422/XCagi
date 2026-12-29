"""Plan revision glue for the existing orchestrator and original tool ledger."""

from __future__ import annotations

from typing import Any

from xcagi_core import (
    freeze_execution_specs,
    freeze_launch_targets,
    revision_failure_scope,
    revision_start_denial,
)

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, active_plan_steps
from app.application.workflow.workflow_types import PlanGraph


def _execution_specs(plan: PlanGraph, context: dict[str, Any]) -> dict:
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    specs = {
        (node.tool_id, node.action): spec
        for node in plan.nodes
        if (spec := get_tool_action_spec(node.tool_id, node.action)) is not None
    }
    if "_actor_authorization" in context:
        from app.application.capability_catalog import authorized_tool_specs

        return authorized_tool_specs(context, include_aiopen=True, specs=specs)
    return specs


def _freeze_desktop_app_targets(plan: PlanGraph, previous: AgentRun | None = None) -> None:
    # Never read the desktop registry for plans without a launch.
    def load():
        from app.application.computer_use import ComputerUseService
        from app.desktop_automation.profiles import ProfileStoreUnavailable

        original = (previous.metadata["plan"].get("metadata") or {}) if previous else {}
        try:
            profiles = {p["app_id"]: p for p in ComputerUseService().list_profiles()}
        except ProfileStoreUnavailable:
            profiles = {}
        return original.get("desktop_app_targets", {}), profiles

    freeze_launch_targets(plan.nodes, plan.metadata, load)


def freeze_plan_contracts(plan: PlanGraph, context: dict[str, Any] | None = None) -> None:
    """Freeze registered outputs and original acceptance without granting authority."""
    _freeze_desktop_app_targets(plan)
    specs = _execution_specs(plan, context or {})
    plan.metadata["tool_schema_digests"] = freeze_execution_specs(
        plan.nodes, specs, plan.metadata.setdefault("node_contracts", {})
    )


def freeze_revision_execution_contracts(previous: AgentRun, plan: PlanGraph) -> None:
    """Bind revised nodes to current host schemas and effective execution policy."""
    from app.application.workflow.planning_graph_policy import effective_execution_policy

    _freeze_desktop_app_targets(plan, previous)
    specs = _execution_specs(plan, previous.metadata.get("runtime_context") or {})
    old_steps = {step.node_id: step for step in active_plan_steps(previous)}
    old_digests = (previous.metadata["plan"].get("metadata") or {}).get("tool_schema_digests") or {}
    approvals = set(plan.metadata.get("approval_required_node_ids") or [])

    def apply(node, spec, approval_required):
        node.risk, node.idempotent = effective_execution_policy(
            node.tool_id, node.action, node.params, risk=spec.risk,
            idempotent=spec.idempotent, approval_required=approval_required,
        )

    plan.metadata["tool_schema_digests"] = freeze_execution_specs(
        plan.nodes, specs, revision=(old_steps, old_digests, approvals, apply)
    )


def check_step_revision(repository: Any, run: AgentRun, step: AgentStep) -> None:
    """A stale in-process graph cannot open another tool effect after a SQL swap."""
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    reason = revision_start_denial(
        run, step, lambda r: active_plan_steps(r, include_compensations=True),
        repository.get(run.run_id),
    )
    if reason:
        raise WorkerLeaseLost(reason)


def local_dependency_block(
    run: AgentRun, plan: PlanGraph, step: AgentStep
) -> dict[str, Any] | None:
    """Guard declared shared-data/resource dependencies beside LangGraph's DAG."""
    from app.application.agent_orchestrator.plan_revision import failure_impact

    scope = revision_failure_scope(active_plan_steps(run), plan, failure_impact, step.node_id)
    if scope is None:
        return None
    _, impact = scope
    step.status = "skipped"
    step.error = "依赖的局部任务尚未恢复，当前节点未执行"
    run.add_event(
        "step.dependency_blocked",
        step.error,
        {"node_id": step.node_id, "root_node_ids": impact.root_node_ids},
    )
    return {
        "success": False,
        "error_code": "dependency_failed",
        "message": step.error,
        "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
    }


def record_local_failures(run: AgentRun, plan: PlanGraph) -> set[str]:
    """Save failure facts for the same native decision owner, never start a model."""
    from app.application.agent_orchestrator.plan_revision import (
        classify_failures,
        failure_impact,
    )

    scope = revision_failure_scope(active_plan_steps(run), plan, failure_impact, None)
    if scope is None:
        return set()
    failures, impact = scope
    results, preserved = classify_failures(run, failures)
    run.metadata["local_failure"] = {
        "protocol": "local_failure.v1",
        "plan_version": (run.metadata.get("plan_revision") or {}).get("version", 0),
        "failures": [result.model_dump() for result in results],
        "impact": impact.model_dump(),
        "preserved_results": preserved,
    }
    run.add_event(
        "plan.local_failure",
        "局部失败已记录，保留独立成果并交还原决策任务",
        {
            "root_node_ids": impact.root_node_ids,
            "affected_node_ids": impact.affected_node_ids,
            "independent_node_ids": impact.independent_node_ids,
        },
    )
    return set(impact.affected_node_ids)
