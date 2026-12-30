"""The parent must not imply receipt or completion for an unresolved employee call."""

import json

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_subtask_contract_group_dispatch import (
    _approve,
    _drain_original,
    _post_native,
)
from tests.test_application.test_subtask_contract_group_dispatch import native_group as native_group


@pytest.mark.parametrize(
    "state,expected",
    [
        ("blocked", "受阻"),
        ("unknown", "核对"),
        ("waiting_approval", "审批"),
        ("waiting_auth", "授权"),
        ("waiting_input", "补充"),
        ("paused", "暂停"),
        ("queued", "排队"),
        ("running", "执行中"),
        ("retrying", "重试"),
        ("pending", "尚未完成"),
        ("processing", "处理中"),
        ("planning", "计划"),
        ("accepted", "已接收"),
    ],
)
def test_employee_message_keeps_original_state_and_run(monkeypatch, state, expected):
    from app.application.employee_runtime import executor
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee

    result = {
        "success": False,
        "execution_state": state,
        "agent_run_id": "original",
        "error": "private diagnostics",
    }
    monkeypatch.setattr(executor, "execute_employee_task_local", lambda *_a, **_kw: result)
    response = _registered_router_employee(
        "execute",
        {"employee_id": "group-reporter", "task": "核对"},
        {"employee_collaboration_run": True},
        "normal",
        "",
    )
    assert response["execution_state"] == state
    assert response["agent_run_id"] == "original"
    assert response["retryable"] is False
    assert expected in response["message"]
    assert ("已接收" in response["message"]) == (state == "accepted")
    assert "private diagnostics" not in response["message"]


def _start_original(state, parent):
    queued_id = parent.run_id
    assert parent.status == "queued" and not parent.tool_calls
    parent = _drain_original(state.repository, state.queue, queued_id)
    if parent.status == "waiting_user":
        parent = _approve(state.repository, parent, state.actor, state.actor.context)
    assert parent.run_id == queued_id and parent.user_id == str(state.actor.user_id)
    return parent


def test_version_change_invalidates_deployment_evidence_without_replaying_employee(
    native_group, monkeypatch
):
    from app.infrastructure.xiaox import policy

    state = native_group
    order, parent = _post_native(state)
    assert state.settings.require_qualified() == state.settings.route
    host = policy.qualification_host_identity()
    changed = {**host, "git_sha": "f" * 40 if host["git_sha"] != "f" * 40 else "e" * 40}
    monkeypatch.setattr(policy, "qualification_host_identity", lambda: changed)
    with pytest.raises(policy.QualificationHostChanged):
        state.settings.require_qualified()

    parent = _start_original(state, parent)
    assert parent.status == "completed"
    (child_id,) = parent.metadata["child_results"]
    child = state.repository.get(child_id)
    contract = child.metadata["subtask_contract"]
    assert child.status == "completed" and child.user_id == parent.user_id
    assert contract["parent_run_id"] == parent.run_id and contract["employee_id"] == "group-reporter"
    assert contract["task_id"] == parent.steps[0].node_id
    (call,) = child.metadata["xiaox_runtime"]["calls"].values()
    read = state.repository.get(call["child_run_id"])
    assert read.metadata["runtime_context"]["parent_run_id"] == child_id
    assert read.status == "completed" and read.user_id == child.user_id
    (tool,) = read.tool_calls
    assert (tool.tool_id, tool.action) == ("business_db", "read")
    runs = {r.run_id: r.to_dict() for r in state.repository.list_recent()}
    assert set(runs) == {parent.run_id, child_id, read.run_id}
    for _ in range(2):
        state.service.get_messages(user_id=state.actor.user_id, group_id=state.group["id"])
        (report,) = state.service._work_dispatch._read_contract_reports(order)
        assert report["success"] is True and report["raw"]["verification_source"] == "original_sql"
    assert len(state.transports) == 1 and not state.model_requests
    assert {r.run_id: r.to_dict() for r in state.repository.list_recent()} == runs
    with pytest.raises(policy.QualificationHostChanged):
        state.settings.require_qualified()


def test_missing_route_before_employee_start_explains_block_without_replay(
    native_group, monkeypatch, tmp_path
):
    from app.application.agent_runtime import gateway
    from app.application.agent_runtime.runtime_error_surface import RUNTIME_SETUP_BLOCKED
    from app.infrastructure.xiaox import policy

    state = native_group
    order, parent = _post_native(state)
    identity = {"user_id": state.actor.user_id, "group_id": state.group["id"]}
    deployment = tmp_path / "missing-route.json"
    deployment.write_text(json.dumps({"runtime_root": str(state.settings.runtime_root)}))
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_CONFIG", str(deployment))
    monkeypatch.setattr(gateway, "runtime_settings", policy.runtime_settings)
    parent = _start_original(state, parent)
    assert parent.status == "blocked"
    receipt = parent.tool_calls[-1].output
    assert receipt["execution_state"] == "blocked"
    assert receipt["retryable"] is False
    assert receipt["data"]["result"]["outputs"][0]["error_code"] == "runtime_policy_blocked"
    assert parent.error == receipt["message"] == RUNTIME_SETUP_BLOCKED
    for _ in range(2):
        history = state.service.get_messages(**identity)
        latest = [row for row in history if row.get("work_order_id") == order["work_order_id"]][-1]
        assert latest["kind"] == "work_progress"
        assert latest["payload"]["success"] is False
        assert "运行配置未通过检查" in latest["body"]
        assert "已接收" not in latest["body"]
    assert not state.transports and not state.model_requests
    assert [r.run_id for r in state.repository.list_recent()] == [parent.run_id]
