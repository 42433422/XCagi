from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock, Mock, patch

import pytest

from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    AgentStep,
    LLMCall,
    ToolCall,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _make_run(user_id: str = "u1", message: str = "hello") -> AgentRun:
    run = AgentRun(user_id=user_id, message=message)
    run.metadata.setdefault("cost_units_total", 0)
    run.metadata.setdefault("ai_cost_units_total", 0)
    return run


def _make_step(
    node_id: str = "n1",
    tool_id: str = "tool_a",
    action: str = "run",
    *,
    risk: str = "low",
    idempotent: bool = True,
    status: str = "pending",
    depends_on: list[str] | None = None,
) -> AgentStep:
    step = AgentStep(
        node_id=node_id,
        tool_id=tool_id,
        action=action,
        risk=risk,
        idempotent=idempotent,
        status=status,  # type: ignore[arg-type]
        depends_on=depends_on or [],
    )
    return step


@pytest.mark.parametrize("key,changed", [
    ("action", 1), ("tool_id", "foreign"), ("params", {"quantity": 9}),
    ("depends_on", ["other"]), ("node_id", "foreign"),
])
def test_raw_approval_requires_original_call(key, changed):
    from app.application.agent_orchestrator.orchestrator import _authorized_step_matches_plan

    run, step = _make_run(), _make_step(action="1")
    node: dict = {"node_id": step.node_id, "tool_id": step.tool_id, "action": "1"}
    run.metadata["plan"] = {"nodes": [node]}
    assert _authorized_step_matches_plan(run, step)
    node[key] = changed
    assert not _authorized_step_matches_plan(run, step)


def test_dispatch_binding_requires_unique_unfinished_call():
    from xcagi_core import plan_dispatch_step

    first, second = _make_step("n1"), _make_step("n2")
    index = {"n1": first, "n2": second}
    assert plan_dispatch_step(index, "", "tool_a", "run") is None
    assert plan_dispatch_step(index, "n2", "tool_a", "run") is second
    first.status = "completed"
    assert plan_dispatch_step(index, "", "tool_a", "run") is second
    second.status = "skipped"
    assert plan_dispatch_step(index, "", "tool_a", "run") is None


def _make_plan(nodes: list[WorkflowNode] | None = None, plan_id: str = "p1") -> PlanGraph:
    return PlanGraph(
        plan_id=plan_id,
        intent="test intent",
        nodes=nodes or [],
        metadata={},
    )


def _make_orchestrator(repo: MagicMock | None = None, executor: MagicMock | None = None):
    repo = repo or MagicMock(spec=InMemoryAgentRunRepository)
    executor = executor or MagicMock()
    repo.save.side_effect = lambda run: run  # return the run unchanged
    return AgentOrchestrator(repository=repo, tool_executor=executor), repo, executor


@patch("app.application.agent_orchestrator.orchestrator.apply_ai_budget_metadata")
def test_start_run_from_plan_auto_execute_false(mock_budget):
    orch, repo, executor = _make_orchestrator()
    plan = _make_plan()
    with (
        patch.object(orch, "_apply_plan"),
        patch.object(orch, "_execute_ready_steps") as mock_exec_steps,
    ):
        orch.start_run_from_plan(user_id="u1", message="msg", plan=plan, auto_execute=False)
        mock_exec_steps.assert_not_called()


def test_continue_run_run_not_found_returns_none():
    orch, repo, _ = _make_orchestrator()
    repo.get.return_value = None

    result = orch.continue_run("nonexistent_run_id")
    assert result is None


@patch("app.application.agent_orchestrator.orchestrator.apply_ai_budget_metadata")
def test_continue_run_no_waiting_step(mock_budget):
    orch, repo, _ = _make_orchestrator()
    run = _make_run()
    run.steps = [_make_step(status="completed")]
    repo.get.return_value = run

    result = orch.continue_run(run.run_id, approved_step_id="")
    assert result is not None
    event_types = [e.event_type for e in result.events]
    assert "run.continue_ignored" in event_types


def test_apply_plan_empty_nodes_sets_blocked():
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    plan = _make_plan(nodes=[])

    with patch(
        "app.application.agent_orchestrator.orchestrator.get_tool_action_spec",
        return_value=None,
    ):
        orch._apply_plan(run, plan)

    assert run.status == "blocked"
    assert run.error != ""
    event_types = [e.event_type for e in run.events]
    assert "planner.blocked" in event_types


@pytest.mark.parametrize(
    "status,approved,matched",
    [("pending", "", False), ("waiting_user", "no_such_id", False), ("waiting_user", "n1", True)],
)
def test_find_waiting_step_matches_pending_approval(status, approved, matched):
    run = _make_run()
    step = _make_step(node_id="n1", status=status)
    run.steps = [step]
    result = AgentOrchestrator._find_waiting_step(run, approved_step_id=approved)
    assert result is (step if matched else None)


def _customer_plan(run, plan_id, **metadata):
    return plan_to_dict(
        PlanGraph(
            plan_id=plan_id,
            intent="read customers",
            nodes=[
                WorkflowNode(
                    node_id=step.node_id,
                    tool_id=step.tool_id,
                    action=step.action,
                    params=step.params,
                    risk=step.risk,
                    idempotent=step.idempotent,
                    depends_on=step.depends_on,
                )
                for step in run.steps
            ],
            metadata=metadata,
        )
    )


@pytest.mark.parametrize("has_receipt", [True, False], ids=["bound-read", "missing-receipt"])
def test_execute_ready_steps_skips_completed_step(trusted_actor, has_receipt, monkeypatch):
    """Recover completed reads without replay, but only finish with an accepted receipt."""
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from tests.test_application.test_xiaox_tools import (
        bind_official_customers,
        official_customers_output,
    )

    actor = trusted_actor(permissions=["customer.view"])
    bind_official_customers(actor, monkeypatch, ("original",))
    orch, _, executor = _make_orchestrator()
    run = _make_run(user_id=str(actor.user_id))
    run.metadata["runtime_context"] = actor.context
    step = _make_step(tool_id="customers", action="query", status="completed")
    step.output = official_customers_output(actor, "")
    run.steps = [step]
    if has_receipt:
        call = ToolCall(
            step_id=step.step_id, node_id=step.node_id, tool_id=step.tool_id, action=step.action
        )
        spec = get_tool_action_spec(step.tool_id, step.action)
        context = {**actor.context, "run_id": run.run_id, "step_id": step.step_id}
        freeze_verification_contract(run, step, call, spec, context)
        call.status = "completed"
        call.output = dict(step.output)
        bind_execution_receipt(call)
        run.tool_calls = [call]
        report = verify_step_result(run=run, step=step, call=call, context=context)
        assert report["status"] == "verified", report
    run.plan_id = "completed-read"
    run.metadata["plan"] = _customer_plan(run, run.plan_id)
    orch._execute_ready_steps(run, runtime_context=actor.context)
    assert run.status == ("completed" if has_receipt else "blocked"), run.error
    assert run.final_output["verification"]["accepted"] is has_receipt
    assert step.status == "completed"
    executor.execute.assert_not_called()
    executor.execute_with_deadline.assert_not_called()


def test_execute_ready_steps_blocks_on_unmet_dependency(trusted_actor):
    """A persisted graph with a missing prerequisite fails closed before execution."""
    actor = trusted_actor(permissions=["customer.view"])
    orch, _, executor = _make_orchestrator()
    run = _make_run(user_id=actor.user_id)
    step = _make_step(node_id="n2", tool_id="customers", action="query", depends_on=["n1"])
    run.steps = [step]
    run.metadata["plan"] = _customer_plan(run, "missing-prerequisite")
    orch._execute_ready_steps(run, runtime_context=actor.context)
    assert run.status == "blocked"
    assert "依赖" in run.error
    assert step.status == "pending"
    executor.execute.assert_not_called()
    executor.execute_with_deadline.assert_not_called()


def test_valid_dependency_waits_for_predecessor_approval(trusted_actor):
    actor = trusted_actor(permissions=["customer.view"])
    orch, _, executor = _make_orchestrator()
    run = _make_run(user_id=actor.user_id)
    upstream = _make_step(node_id="n1", tool_id="customers", action="query", risk="high")
    downstream = _make_step(node_id="n2", tool_id="customers", action="query", depends_on=["n1"])
    run.steps = [upstream, downstream]
    run.metadata["plan"] = _customer_plan(run, "approved-prerequisite", approval_required_node_ids=["n1"])
    orch._execute_ready_steps(run, runtime_context=actor.context)
    assert run.status == "waiting_user", run.error
    assert upstream.status == "waiting_user"
    assert downstream.status == "pending"
    executor.execute.assert_not_called()
    executor.execute_with_deadline.assert_not_called()


def test_record_tool_usage_entry_zero_cost_units_skips_billing():
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    tool_call = ToolCall(step_id="s1", node_id="n1", tool_id="tool_a", action="run", cost_units=0)
    result = orch._record_tool_usage_entry(run, tool_call)
    assert result is True
    assert tool_call.metadata["usage_ledger"]["status"] == "not_required"


def test_record_tool_usage_entry_already_set_rechecks_original_receipt():
    """A cached projection cannot authorize an invocation by itself."""
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    tool_call = ToolCall(step_id="s1", node_id="n1", tool_id="tool_a", action="run", cost_units=5)
    key = f"{run.run_id}:{tool_call.call_id}:tool_call"
    tool_call.metadata["usage_ledger"] = {"status": "recorded", "usage_id": "uid_1", "usage_key": key}
    billing_mod = MagicMock()
    billing_mod.record_tool_usage.return_value = {
        "usage_id": "uid_1", "usage_key": key, "entry_type": "tool_call",
        "cost_units": 5, "billing_status": "debited", "wallet_debit": {"status": "debited"},
    }
    with patch.dict("sys.modules", {"app.infrastructure.billing.model_usage": billing_mod}):
        assert orch._record_tool_usage_entry(run, tool_call) is True
        billing_mod.record_tool_usage.return_value["refund"] = {"status": "refunded"}
        assert orch._record_tool_usage_entry(run, tool_call) is False
    assert billing_mod.record_tool_usage.call_count == 2
    assert all(call.kwargs["usage_key"] == key for call in billing_mod.record_tool_usage.call_args_list)


@pytest.mark.parametrize(
    "billing_status",
    ["insufficient_balance", "market_debit_failed", "market_debit_pending", None],
    ids=lambda status: status or "storage_failure",
)
def test_record_tool_usage_entry_denial_survives_reentry(billing_status):
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    tool_call = ToolCall(step_id="s1", node_id="n1", tool_id="tool_a", action="run", cost_units=5)
    key = f"{run.run_id}:{tool_call.call_id}:tool_call"
    billing_mod = MagicMock()
    record = billing_mod.record_tool_usage
    if billing_status is None:
        record.side_effect = sqlite3.OperationalError("database is locked")
    else:
        record.return_value = {
            "usage_id": "uid_1", "usage_key": key, "entry_type": "tool_call",
            "billing_status": billing_status, "billing_source": "market_wallet",
            "cost_units": 5, "wallet_debit": {"status": billing_status},
        }
    with patch.dict("sys.modules", {"app.infrastructure.billing.model_usage": billing_mod}):
        for _ in range(2):
            assert orch._record_tool_usage_entry(run, tool_call) is False
            assert run.status == "failed"
            if billing_status is None:
                assert tool_call.metadata["usage_ledger"]["status"] == "failed"
                assert run.metadata["tool_usage_ledger_status"] == "failed"
            else:
                assert tool_call.metadata["billing_status"] == billing_status
            run.status = "running"
    assert [call.kwargs["usage_key"] for call in record.call_args_list] == [key, key]
    if billing_status is not None:
        assert run.metadata["tool_usage_entry_count"] == 1


@pytest.mark.parametrize(
    "status,cost,debit",
    [("debited", 3, {"amount": 3, "status": "debited"}), ("insufficient_balance", 5, {})],
)
def test_record_tool_usage_entry_wallet_status(status, cost, debit):
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    tool_call = ToolCall(step_id="s1", node_id="n1", tool_id="tool_a", action="run", cost_units=cost)
    billing_mod = MagicMock()
    billing_mod.record_tool_usage.return_value = {
        "usage_id": "uid_1",
        "usage_key": "key_1",
        "entry_type": "tool_call",
        "billing_status": status,
        "billing_source": "wallet",
        "cost_units": cost,
        "wallet_debit": debit,
    }
    with patch.dict("sys.modules", {"app.infrastructure.billing.model_usage": billing_mod}):
        result = orch._record_tool_usage_entry(run, tool_call)
    if status == "debited":
        assert result is True
        assert tool_call.metadata.get("wallet_debit") == debit
    else:
        assert result is False
        assert run.status == "failed"


def test_record_tool_usage_refund_empty_refund_retains_failed_intent():
    """An empty refund receipt must remain eligible for reconciliation."""
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    tool_call = ToolCall(step_id="s1", node_id="n1", tool_id="tool_a", action="run", cost_units=5)
    tool_call.metadata["usage_ledger"] = {"usage_key": "key_1", "status": "recorded"}
    fake_entry = {"refund": {}}
    billing_mod = MagicMock()
    billing_mod.refund_tool_usage = MagicMock(return_value=fake_entry)
    with patch.dict("sys.modules", {"app.infrastructure.billing.model_usage": billing_mod}):
        orch._record_tool_usage_refund(run, tool_call, reason="failed")

    assert tool_call.metadata["wallet_refund"]["status"] == "failed"


@pytest.mark.parametrize(
    "override,expected",
    [
        ({"params": {"x": 1}, "set_params": {"y": 2}}, {"x": 1}),
        ({"patch_params": {"z": 3}}, {"z": 3}),
        ({"retry": True}, {}),
    ],
)
def test_params_patch_from_repair(override, expected):
    assert AgentOrchestrator._params_patch_from_repair(override) == expected


@pytest.mark.parametrize(
    "risk,idempotent,code",
    [("low", True, "tool_billing_blocked"), ("high", False, "some_error")],
)
def test_repair_denied_for_billing_or_manual_execution(risk, idempotent, code):
    orch, _, _ = _make_orchestrator()
    step = _make_step(risk=risk, idempotent=idempotent)
    step.output = {"error_code": code}
    assert orch._prepare_repair_or_retry(_make_run(), step, runtime_context={}) is False


@pytest.mark.parametrize(
    ("policy_decision", "allowed", "requires_confirmation", "expected"),
    [
        ("require_human", False, True, False),
        ("cooldown", False, True, False),
        ("blocked", False, False, False),
        ("allow", False, False, False),
        ("approved", True, True, False),
        ("approved", True, False, True),
    ],
)
def test_auto_execution_respects_autonomy_policy(
    monkeypatch, policy_decision, allowed, requires_confirmation, expected
):
    from app.application.agent_orchestrator.run_repair import RunRepair
    from app.domain.autonomy.autonomy_guard import get_autonomy_guard
    from app.domain.autonomy.risk_types import RiskDecision, RiskLevel

    decision = RiskDecision(
        requires_confirmation=requires_confirmation,
        reason="policy test",
        allowed=allowed,
        risk_level=RiskLevel.MEDIUM,
        decision=policy_decision,
    )
    guard = get_autonomy_guard()
    step = _make_step(
        tool_id="dataset_rag", action="ingest_document", risk="medium", idempotent=False
    )
    context = {"chat_approval_mode": "auto"}
    assert guard.get_action_spec(step.tool_id, step.action)["risk"] == "medium"
    evaluate = Mock(return_value=decision)
    monkeypatch.setattr(guard, "evaluate", evaluate)

    assert RunRepair.can_auto_execute(step, context) is expected
    evaluate.assert_called_once_with(
        {"action": "dataset_rag.ingest_document", "tool_id": step.tool_id, "operation": step.action},
        context,
        action_id=f"auto_approval:{step.step_id}",
        source="agent_orchestrator.chat_auto_approval",
    )


def test_auto_execution_rejects_an_unregistered_action():
    from app.application.agent_orchestrator.run_repair import RunRepair

    step = _make_step(
        tool_id="unknown_tool", action="unknown_action", risk="medium", idempotent=False
    )
    assert RunRepair.can_auto_execute(step, {"chat_approval_mode": "auto"}) is False


def test_prepare_repair_or_retry_limit_exceeded_returns_false():
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    run.metadata["plan"] = {
        "metadata": {"repair_overrides": {"n1": {"max_attempts": 1, "params": {"k": "v"}}}}
    }
    step = _make_step(node_id="n1", risk="low", idempotent=True)
    step.output = {"error_code": "some_error"}
    step.max_repair_attempts = 1
    # Already one repair attempt → limit reached
    step.repair_history.append({"attempt_count": 1})

    result = orch._prepare_repair_or_retry(run, step, runtime_context={})
    assert result is False


def test_refresh_llm_metadata_with_llm_calls():
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    run.metadata["cost_units_total"] = 0
    run.metadata["ai_cost_units_total"] = 0
    call = LLMCall(
        provider_id="prov_1",
        provider="openai",
        model="gpt-4o",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost_units=3,
    )
    run.llm_calls.append(call)

    with (
        patch("app.application.agent_orchestrator.orchestrator.refresh_ai_budget_metadata"),
        patch(
            "app.application.agent_orchestrator.orchestrator.get_tool_action_spec",
            return_value=None,
        ),
    ):
        orch._refresh_llm_metadata(run)

    assert run.metadata["llm_provider"] == "openai"
    assert run.metadata["llm_model"] == "gpt-4o"
    assert run.metadata["llm_call_count"] == 1
    assert run.metadata["llm_cost_units_total"] == 3


@pytest.mark.parametrize(
    "artifacts,expected",
    [
        ({"artifact_type": "image", "name": "photo.png", "uri": "s3://bucket/photo"}, "image"),
        ([{"artifact_type": "", "name": "empty.txt"},
          {"artifact_type": "document", "name": "valid.pdf"}], "document"),
    ],
)
def test_attach_artifacts_from_payload_keeps_only_typed_records(artifacts, expected):
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    orch._attach_artifacts_from_payload(run, {"artifacts": artifacts}, source="test")
    assert [a.artifact_type for a in run.artifacts] == [expected]


def test_artifact_attachment_does_not_call_unavailable_dataset_service():
    """Recording evidence must not perform an implicit dataset operation."""
    orch, _, _ = _make_orchestrator()
    run = _make_run()
    payload = {
        "artifacts": {
            "artifact_type": "excel_records",
            "name": "import-preview",
            "metadata": {"text": "one row"},
        }
    }
    service = MagicMock()
    service.ingest_document.side_effect = sqlite3.OperationalError("database unavailable")

    with patch(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service",
        return_value=service,
    ):
        orch._attach_artifacts_from_payload(run, payload, source="test")

    assert len(run.artifacts) == 1
    assert run.artifacts[0].metadata["skip_dataset_ingest"] is True
    service.ingest_document.assert_not_called()
    assert run.events[-1].event_type == "artifact.attached"
