"""Execution failures retain their original stage across SQL reloads."""

import json

import pytest

from app.domain.task_lifecycle.action_feedback import worker_failure
from app.domain.task_lifecycle.agent_runtime_results import (
    read_failure_message,
    terminal_read_failure,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.receipts import call_feedback
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import (
    _action_args,
    _evidence,
    _execute,
    _reopen_sql_store,
)
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


@pytest.mark.parametrize(
    "error,kind,hint",
    [(TimeoutError, "transient", "暂时不可用"), (PermissionError, "permission", "权限不足"),
     (ImportError, "permanent", "检查服务配置"), (TypeError, "programming", "程序错误")],
)
@pytest.mark.parametrize("started", [True, False])
def test_dispatch_failure_reopens_with_original_stage(
    bridge_setup, monkeypatch, error, kind, hint, started
):
    setup = bridge_setup
    dispatched = []

    def fail(run_id):
        dispatched.append(run_id)
        if started:
            child = setup.store.repository.get(run_id)
            child.steps[0].status = "running"
            child.steps[0].attempt_count = 1
            setup.store.repository.save(child)
        raise error("private diagnostic")

    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", fail)
    args = _action_args("customers", "query", {}, call_id="first")
    if kind == "programming":
        # Observe the actual settlement before the dispatcher re-raises.
        capture, receipts = setup.bridge._evidence, []

        def observe(*args, **kwargs):
            receipts.append(capture(*args, **kwargs))
            return receipts[-1]

        monkeypatch.setattr(setup.bridge, "_evidence", observe)
        with pytest.raises(error, match="private diagnostic"):
            _execute(setup, args)
        (result,) = receipts
        if started:
            with pytest.raises(XiaoxBindingError) as denied:
                _evidence(setup, "first")
            assert denied.value.code == "reconciliation_required"
        else:
            assert _evidence(setup, "first")["run_id"] == result["run_id"]
    else:
        result = _execute(setup, args)
    reopened = _reopen_sql_store(setup)
    (original,) = reopened.receipt_snapshot(setup.run.run_id)
    feedback = call_feedback(reopened.get(setup.run.run_id), "first")
    assert dispatched == [result["run_id"]] == [feedback["child_run_id"]]
    child = reopened.repository.get(result["run_id"])
    assert child.metadata["worker_failure_event_id"] in {e.event_id for e in child.events}
    for view in (result, result["feedback"], original["receipt"], feedback):
        assert view["failure_stage"] == ("execution_unknown" if started else "dispatch")
        assert view["failure_kind"] == kind
        assert view["error_code"] == "worker_execution_failed"
        assert "private diagnostic" not in json.dumps(view)
    assert feedback["replay_original_call"] is False
    if started:
        assert result["reconciliation_required"] is True
        assert feedback["allowed_actions"] == ["task_evidence"]
    else:
        assert result["status"] == "failed"
        assert feedback["disposition"] == "replan_remaining"

        assert terminal_read_failure([original])
        text = read_failure_message([original])
        assert "未启动" in text
        assert hint in text
        for key in ("child_run_id", "child_task_id"):
            assert "未启动" not in read_failure_message([{**original, key: "other"}])
        assert not worker_failure(child, {**original, "read_only": False})
        assert not worker_failure(child, {**original, "child_run_id": "other"})
        child.final_output["business_result"]["success"] = True
        assert not worker_failure(child, original)
    child.metadata["worker_failure_event_id"] = "stale"
    assert not worker_failure(child, original)


def test_only_bound_declined_reads_can_suggest_parameter_correction():
    from app.domain.task_lifecycle.action_feedback import bound_tool_diagnostic, recovery_choices

    action = {"tool_id": "catalog", "action": "query", "params": {"key": "value"}}
    output = {"success": False, "execution_status": "not_started", "retryable": False,
              "error_code": "catalog_invalid_key", "stage": "query", "parameter_correction": True}
    step = {**action, "status": "failed", "output": output, "call_id": "call", "step_id": "step",
            "metadata": {"error_code": output["error_code"]}}
    receipt = {"status": "blocked", "success": False, "verified": False, "verification": {"accepted": False},
               "run_id": "child", "task_id": "task", "tool_calls": [step]}
    call = {**action, "state": "blocked", "child_run_id": "child", "child_task_id": "task",
            "read_only": True, "receipt": receipt}
    assert recovery_choices(call)["disposition"] == "replan_remaining"
    for changed in (
        {"read_only": False}, {"params": {}}, {"child_run_id": "another"},
        {"receipt": {**receipt, "reconciliation_required": True}},
        {"receipt": {**receipt, "pending_approval": True}},
    ):
        assert recovery_choices({**call, **changed})["allowed_actions"] == ["task_evidence"]
    for changed in ({"parameter_correction": False}, {"http_status": 403}, {"execution_status": "unknown"},
                    {"stage": "private text"}, {"retryable": True}):
        step["output"] = {**output, **changed}
        assert recovery_choices(call)["allowed_actions"] == ["task_evidence"]
    for code in ("Invalid payload with private text", "invalid_" + "x" * 100, "bad_code\n"):
        step.update(output={**output, "error_code": code}, metadata={"error_code": code})
        assert not bound_tool_diagnostic(call, step)
