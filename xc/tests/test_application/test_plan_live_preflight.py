"""Live resource availability is checked for the full plan before its first effect."""

import copy
from unittest.mock import Mock

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator, _execution_registry
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import (
    Branch,
    PlanGraph,
    WorkflowNode,
    plan_fingerprint,
    plan_from_dict,
    plan_to_dict,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _node(node_id, tool_id, action, dependencies=()):
    spec = get_tool_action_spec(tool_id, action)
    return WorkflowNode(
        node_id,
        tool_id,
        action,
        params={},
        risk=spec.risk,
        idempotent=spec.idempotent,
        depends_on=list(dependencies),
    )


def test_live_preflight_refreshes_contract_for_each_node_and_attempt(monkeypatch):
    from dataclasses import replace

    from app.application.agent_orchestrator import tool_spec
    from app.application.workflow.planning_graph_policy import validate_required_params
    from tests.pure_builders import customers_registry

    plan = PlanGraph("live", "query", nodes=[_node(i, "customers", "query") for i in ("a", "b")])
    spec = get_tool_action_spec("customers", "query")
    updated = replace(spec, input_schema={"type": "object", "required": ["new_field"]})
    lookup = Mock(side_effect=[spec, updated, updated])
    monkeypatch.setattr(tool_spec, "get_tool_action_spec", lookup)
    registry = customers_registry()
    assert "节点 b 未通过" in validate_required_params(plan, registry)
    registry["customers"]["actions"]["query"]["input_schema"] = {}
    assert "节点 a 未通过" in validate_required_params(plan, registry)
    assert lookup.call_count == 3


def test_planned_registry_only_copies_requested_tools(trusted_actor, monkeypatch):
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2

    actor = trusted_actor(role="admin", tier="admin")
    plan = PlanGraph("scoped", "customers", nodes=[_node("read", "customers", "query")])
    expected = _execution_registry(actor.context)["customers"]
    expected["actions"] = {"query": expected["actions"]["query"]}
    original, copied = ToolActionSpecV2.to_dict, set()

    def project(spec):
        copied.add(spec.tool_id)
        return original(spec)

    monkeypatch.setattr(ToolActionSpecV2, "to_dict", project)
    assert _execution_registry(actor.context, plan) == {"customers": expected}
    assert copied == {"customers"}


def _start(actor, plan, *, context=None, message=None, **options):
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    dispatcher = Mock()
    runner = AgentOrchestrator(repository=repository, tool_executor=dispatcher)
    run = runner.start_run_from_plan(
        user_id=str(actor.user_id), message=message or plan.intent, plan=plan,
        runtime_context=actor.context if context is None else context, **options,
    )
    return runner, run, dispatcher, repository


def _inspect_plan(plan_id):
    return PlanGraph(plan_id, "query then inspect", nodes=[
        _node("query", "customers", "query"),
        _node("inspect", "desktop_automation", "computer_observe", ["query"]),
    ])


def test_disabled_later_resource_rejects_before_any_earlier_dispatch(trusted_actor, monkeypatch):
    actor = trusted_actor(role="admin", tier="admin")
    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "1")
    registry = _execution_registry(actor.context)
    assert "computer_observe" in registry["desktop_automation"]["actions"]
    runner, run, dispatcher, _ = _start(actor, _inspect_plan("live-preflight"), auto_execute=False)
    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "0")
    assert runner._preflight_resume_plan(run, actor.context)
    runner._execute_ready_steps(run, runtime_context=actor.context)
    assert run.status == "blocked" and "未授权" in run.error
    assert "desktop_automation" in run.error
    dispatcher.execute_with_deadline.assert_not_called()
    assert run.tool_calls == []
    assert run.metadata["decomposition_quality_contract"]["sha256"]
    assert run.metadata["decomposition_plan_history"]


def test_plan_evaluation_freezes_in_original_sql_before_dispatch(trusted_actor):
    actor = trusted_actor(role="admin", tier="admin")
    plan = PlanGraph(
        "freeze-before-dispatch", "query customers", nodes=[_node("query", "customers", "query")]
    )
    _, run, dispatcher, repository = _start(actor, plan, auto_execute=False)
    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory, auto_create=False)
    original = reopened.get(run.run_id)
    frozen = copy.deepcopy(original.metadata["decomposition_quality_contract"])
    history = copy.deepcopy(original.metadata["decomposition_plan_history"])
    assert frozen["sha256"] and history[0]["plan"]["plan_id"] == plan.plan_id
    assert original.status == "queued" and not original.tool_calls
    dispatcher.execute_with_deadline.assert_not_called()
    original.metadata["decomposition_quality_contract"]["sha256"] = "f" * 64
    with pytest.raises(ValueError, match="frozen quality contract"):
        repository.save(original)
    preserved = reopened.get(run.run_id)
    assert preserved.metadata["decomposition_quality_contract"] == frozen
    assert preserved.metadata["decomposition_plan_history"] == history


def test_live_registry_rejects_disconnected_resource(trusted_actor, monkeypatch):
    actor = trusted_actor(role="admin", tier="admin")
    monkeypatch.setattr(
        "app.application.tools.kellai.connection_scope", lambda *_a, **_kw: {"available": True}
    )
    assert "kellai" in _execution_registry(actor.context)
    monkeypatch.setattr(
        "app.application.tools.kellai.connection_scope", lambda *_a, **_kw: {"available": False}
    )
    assert "kellai" not in _execution_registry(actor.context)


def test_denied_later_node_preserves_reason_without_earlier_dispatch(trusted_actor, monkeypatch):
    actor = trusted_actor(role="admin", tier="admin")
    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "1")
    context = {**actor.context, "employee_tool_allowlist": ["customers"]}
    runner, run, dispatcher, _ = _start(
        actor, _inspect_plan("permission-preflight"), context=context, auto_execute=False,
    )
    assert runner._preflight_resume_plan(run, context) == "计划权限复核未通过，拒绝续跑"
    runner._execute_ready_steps(run, runtime_context=context)
    assert run.status == "blocked"
    assert run.steps[1].output["error_code"] == "tool_permission_denied"
    assert run.steps[1].output["reason"] == "employee_tool_not_granted"
    audit = next(e for e in run.events if e.event_type == "workflow.plan_audit_rejected")
    assert audit.data["error_code"] == "tool_permission_denied"
    assert audit.data["execution_started"] is False
    assert all(step.status == "pending" for step in run.steps)
    assert run.tool_calls == []
    dispatcher.execute_with_deadline.assert_not_called()


def test_invalid_downstream_index_blocks_entire_plan_before_first_call(trusted_actor, monkeypatch):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(role="admin", tier="admin")
    lookup = _node("lookup", "customers", "query")
    read = _node("read", "business_db", "read", ["lookup"])
    read.params = {"entity": "customers", "id": "{{lookup.data[1].id}}"}
    plan = PlanGraph("bad-index", "query customers", nodes=[lookup, read])
    _, run, dispatcher, _ = _start(actor, plan, message="查询客户详情")
    assert run.status == "blocked" and "参数引用路径无效" in run.error
    assert not run.tool_calls
    dispatcher.execute_with_deadline.assert_not_called()


def test_frozen_graph_detaches_nested_evidence_and_rejects_partial_restore():
    node = WorkflowNode("n", "t", "a", {"x": [1]}, branches=[Branch("next", {"key": ["v"]})])
    plan = PlanGraph("p", "test", nodes=[node], metadata={"review": [True]})
    saved = plan_to_dict(plan)
    restored = plan_from_dict(saved)
    assert plan_fingerprint(restored) == plan_fingerprint(plan)
    saved["metadata"]["review"].clear()
    saved["nodes"][0]["params"]["x"].clear()
    saved["nodes"][0]["branches"][0]["condition"]["key"].clear()
    assert restored == plan
    assert node.params == {"x": [1]} and plan.metadata == {"review": [True]}
    assert node.branches[0].condition == {"key": ["v"]}
    with pytest.raises(KeyError):
        plan_from_dict({"nodes": [{"branches": [{}]}]})
    with pytest.raises(TypeError):
        plan_from_dict({"nodes": [saved["nodes"][0], None]})


def test_duplicate_step_does_not_override_the_audited_node(trusted_actor):
    actor = trusted_actor(role="admin", tier="admin")
    plan = PlanGraph("single", "query", nodes=[_node("n", "customers", "query")])
    runner, run, dispatcher, _ = _start(actor, plan, auto_execute=False)
    assert not runner._preflight_resume_plan(run, actor.context)
    extra = copy.deepcopy(run.steps[0])
    extra.step_id += "-duplicate"
    run.steps.append(extra)
    assert "执行步骤不一致" in runner._preflight_resume_plan(run, actor.context)
    dispatcher.execute_with_deadline.assert_not_called()


def test_resume_rechecks_call_after_live_validation(trusted_actor, monkeypatch):
    from app.application.workflow import planning_graph_policy as policy

    actor = trusted_actor(role="admin", tier="admin")
    plan = PlanGraph("live", "query", nodes=[_node("n", "customers", "query")])
    runner, run, dispatcher, _ = _start(actor, plan, auto_execute=False)
    original = policy.validate_required_params
    checked = []

    def refresh(plan, registry):
        checked.append(plan)
        error = original(plan, registry)
        plan.nodes[0].params["query"] = "changed after permission check"
        return error

    monkeypatch.setattr(policy, "validate_required_params", refresh)
    assert "参数或依赖已变化" in runner._preflight_resume_plan(run, actor.context)
    checked.clear()
    runner._execute_ready_steps(run, runtime_context=actor.context)
    assert len(checked) == 1
    assert "query" not in run.metadata["decomposition_plan_history"][-1]["plan"]["nodes"][0]["params"]
    assert run.status == "blocked"
    rejected = [e.data for e in run.events if e.event_type == "workflow.plan_audit_rejected"]
    assert len(rejected) == 1 and rejected[0]["node_id"] == "n"
    assert rejected[0]["execution_started"] is False
    assert run.tool_calls == []
    dispatcher.execute_with_deadline.assert_not_called()


def test_rejected_restart_preserves_original_effect_and_prior_reconciliation(trusted_actor, monkeypatch):
    from app.application.agent_orchestrator import orchestrator

    actor = trusted_actor(role="admin", tier="admin")
    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "1")
    context = {**actor.context, "employee_tool_allowlist": ["customers"]}
    runner, run, dispatcher, repository = _start(
        actor, _inspect_plan("rejected-restart"), context=context, auto_execute=False,
    )
    step = run.steps[-1]
    step.status = "completed"
    step.output = {"success": True, "receipt": "original"}
    run.metadata["recovery"] = {
        "state": "manual_reconciliation_required", "step_ids": ["older", "older"],
    }
    # An absent registration on restart makes even a previously safe step uncertain.
    monkeypatch.setattr(orchestrator, "get_tool_action_spec", lambda *_: None)
    runner._execute_ready_steps(run, runtime_context=context)
    saved = repository.get(run.run_id)
    assert saved.status == "blocked" and saved.metadata["non_retryable"] is True
    assert saved.steps[-1].output == {"success": True, "receipt": "original"}
    ids = sorted(["older", step.step_id])
    assert saved.metadata["recovery"]["step_ids"] == ids
    audit = next(e for e in saved.events if e.event_type == "workflow.plan_audit_rejected")
    assert audit.data["completed_non_idempotent_step_ids"] == ids
    assert audit.data["execution_started"] is False
    dispatcher.execute_with_deadline.assert_not_called()
