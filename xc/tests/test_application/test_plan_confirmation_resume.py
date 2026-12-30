"""计划级确认：暂停后用同一计划续跑（等价 interrupt + resume），不再要求重新规划。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.clarification import (
    ClarificationAnswerError,
    apply_plan_confirmation,
    is_plan_confirmation,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep


@pytest.fixture
def gate():
    preview = AgentStep(
        "preview_scope", "business_db", "read", {"entity": "customers"},
        status="completed", output={"success": True, "data": []},
    )
    confirm = AgentStep(
        "confirm_clear", "clarify", "ask", {"question": "回复「确认」执行"},
        status="waiting_user", depends_on=[preview.node_id],
        output={"requires_confirmation": True, "answer_key": "confirmed"},
    )
    clear = AgentStep("clear_customers", "customers", "clear", risk="high", depends_on=[confirm.node_id])
    run = AgentRun(
        user_id="2", message="清理一下全部数据库", run_id="run_plan_confirm",
        status="waiting_user", steps=[preview, confirm, clear],
    )
    return run, confirm


def test_unbound_clarify_is_a_plan_confirmation(gate):
    assert is_plan_confirmation(gate[1]) is True


@pytest.mark.parametrize(
    "params",
    [
        {"question": "补客户", "target_node_id": "clear_customers"},
        {"question": "补客户", "clarification": {"reason": "missing_required"}},
    ],
)
def test_bound_or_detailed_clarify_is_not_a_plan_confirmation(params):
    step = AgentStep(node_id="c", tool_id="clarify", action="ask", params=params)
    assert is_plan_confirmation(step) is False


@pytest.mark.parametrize("approved", [True, False])
def test_confirmation_preserves_original_business_steps(gate, approved):
    run, confirm = gate
    apply_plan_confirmation(run, step_id=confirm.step_id, confirmed=approved)
    assert confirm.status == ("completed" if approved else "failed")
    assert confirm.output["answer_confirmed"] is approved
    assert run.status == ("queued" if approved else "cancelled")
    assert run.error == ("" if approved else "用户取消确认")
    assert run.steps[0].status == "completed"
    assert run.steps[2].status == "pending"
    with pytest.raises(ClarificationAnswerError):
        apply_plan_confirmation(run, step_id=confirm.step_id, confirmed=approved)


def test_plan_confirmation_requires_a_waiting_gate(gate):
    run, confirm = gate
    run.status = "running"
    with pytest.raises(ClarificationAnswerError):
        apply_plan_confirmation(run, step_id=confirm.step_id, confirmed=True)


@pytest.mark.parametrize("selector", ["step_id", "node_id"])
def test_orchestrator_resumes_in_place_instead_of_replanning(monkeypatch, gate, selector):
    from app.application.agent_orchestrator import AgentOrchestrator

    run, confirm = gate
    orchestrator = AgentOrchestrator.__new__(AgentOrchestrator)
    orchestrator._repo = SimpleNamespace(
        get={run.run_id: run}.get, save_if_unchanged=lambda current, previous: True,
    )
    executed = []

    monkeypatch.setattr(
        orchestrator,
        "_execute_with_durable_lease",
        lambda current, runtime_context=None: (
            executed.append(current.run_id),
            setattr(current, "status", "completed"),
        ),
    )
    result = orchestrator.continue_plan_confirmation(
        run.run_id,
        answered_by="2",
        clarification_step_id=getattr(confirm, selector),
        confirmed=True,
    )
    assert result is run
    assert executed == [run.run_id]
    assert run.status == "completed"


def test_confirmation_decision_parsing():
    from app.application.workflow.clarification_selection import plan_confirmation_decision

    assert plan_confirmation_decision("确认清空全部") is None
    assert plan_confirmation_decision("确认") is True
    assert plan_confirmation_decision("可以，执行") is True
    assert plan_confirmation_decision("取消") is False
    assert plan_confirmation_decision("不要清空了") is False
    assert plan_confirmation_decision("改成只清空客户") is None
    assert plan_confirmation_decision("确认，但换成第二个") is None
    assert plan_confirmation_decision("可以换成上个月吗") is None
