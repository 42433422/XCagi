"""Synthetic business-adapter checks; no real WeChat, private store or send."""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from app.application.tools.wechat_tools import run_tool_sync
from app.domain.task_lifecycle.results import (
    execution_queue_pending,
    execution_result_pending_state,
    execution_result_requires_reconciliation,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


@pytest.fixture
def adapter(monkeypatch):
    directory = ModuleType("app.application.wechat_local_db")
    directory.list_chats = lambda **_: {"ok": True, "items": [{"name": "合成联系人", "unread": 0}], "total": 1}
    directory.list_groups = lambda **_: {"ok": True, "items": [], "total": 0}
    transport = ModuleType("app.application.wechat_reception")
    calls = []
    result = {"ok": True, "id": "wxactive-testonly"}
    def enqueue(*args, **kwargs):
        calls.append((args, kwargs))
        return dict(result)
    transport.enqueue_wechat_active = enqueue
    monkeypatch.setitem(sys.modules, directory.__name__, directory)
    monkeypatch.setitem(sys.modules, transport.__name__, transport)
    monkeypatch.setattr("app.utils.deployment.is_desktop_mode", lambda: True)
    monkeypatch.setattr("app.infrastructure.aiopen.principal_context.current_screen_principal", lambda: None)
    return result, calls


@pytest.mark.parametrize("action", ["chats", "groups"])
def test_directory_cannot_prove_replied_even_when_zero_unread_or_empty(adapter, action):
    result = run_tool_sync(action, {}, {"user_id": "synthetic-owner"})
    assert result["success"] is True
    assert result["evidence_scope"] == "conversation_directory_summary"
    assert set(result["delivery_evidence"].values()) == {"unknown"}
    assert "未读为0不代表已回复" in result["message"]
    assert "不证明从未联系" in result["message"]
    assert adapter[1] == []


def test_queue_accepted_is_nonterminal_under_real_result_contract(adapter):
    result = run_tool_sync("send", {"target": "合成联系人", "text": "合成测试"}, {"user_id": "synthetic-owner"})
    assert result["queued"] is True and result["request_id"] == "wxactive-testonly"
    assert result["retryable"] is False
    assert execution_result_pending_state(result) == "pending"
    assert execution_queue_pending(result) == "pending"
    assert all(result["delivery_evidence"][key] == "unverified"
               for key in ("channel_sent", "recipient_received", "recipient_confirmed"))
    assert len(adapter[1]) == 1


def test_ack_without_original_ID_is_unknown_not_safe_to_resend(adapter):
    adapter[0].pop("id")
    result = run_tool_sync("send", {"target": "合成联系人", "text": "合成测试"}, {"user_id": "synthetic-owner"})
    assert result["success"] is False
    assert result["retryable"] is False
    assert execution_result_requires_reconciliation(result)
    assert len(adapter[1]) == 1


def test_existing_access_denial_never_calls_transport(adapter):
    result = run_tool_sync("send", {"target": "合成联系人", "text": "合成测试"}, {})
    assert result["code"] == "PERMISSION_DENIED"
    assert adapter[1] == []


def test_pending_and_read_only_never_close_followup_from_model_text(adapter):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.domain.task_lifecycle.agent_runtime_results import (
        base_runtime_result,
        classify_runtime_result,
    )

    parent = AgentRun("synthetic-owner", "向合成联系人发送跟进并确认对方收到", intent="xiaox.runtime")
    contract = build_goal_contract(parent)
    read = run_tool_sync("chats", {}, {"user_id": "synthetic-owner"})
    queued = run_tool_sync("send", {"target": "合成联系人", "text": "合成测试"}, {"user_id": "synthetic-owner"})

    def row(action, receipt, state, *, read_only):
        return {
            "call_id": action, "child_run_id": "synthetic-" + action,
            "child_task_id": "task-" + action, "tool_id": "wechat", "action": action,
            "read_only": read_only, "state": state, "params": {},
            "receipt": {**receipt, "status": state, "verified": read_only},
        }

    rows = [row("chats", read, "completed", read_only=True)]
    for evidence in (rows, rows + [row("send", queued, "pending", read_only=False)]):
        final = base_runtime_result(parent.run_id)
        final["output"] = "已经发送且对方收到，任务100%完成"
        classify_runtime_result(final, evidence, {"goal_contract": contract}, "business", "completed")
        assert final["business_completed"] is False
    assert len(adapter[1]) == 1


@pytest.mark.parametrize("followup", [False, True])
def test_actual_authorized_read_receipt_and_original_goal_gate(
    adapter, trusted_actor, monkeypatch, tmp_path, setup_runtime, followup
):
    import asyncio
    import copy

    from app.domain.task_lifecycle.runtime_receipts import receipt_read_complete
    from tests.fixtures.xiaox_runtime import Store, Transport, completed
    from tests.test_application.test_xiaox_tools import _action_args, _execute, _make_bridge

    prompt = "向合成联系人发送跟进并确认对方收到" if followup else "读取微信会话名单"
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read", customer_names=(),
        direct=True, message=prompt,
    )
    result = _execute(setup, _action_args("wechat", "chats", {}, call_id="directory-read"))
    assert result["success"] is True and result["contract_checked"] is True, result
    rows = setup.store.receipt_snapshot(setup.run.run_id)
    assert len(rows) == 1 and receipt_read_complete(rows[0], peers=rows)
    assert rows[0]["fingerprint"]
    assert rows[0]["receipt"]["tool_calls"]
    assert rows[0]["receipt"]["tool_calls"][0]["output"]["evidence_scope"] == "conversation_directory_summary"

    # The actual runtime, original validator and exact persisted receipt run
    # unchanged; only the independent model reviewer has controlled outcomes.
    store = Store(goal_kind="read", rows=rows)
    store.run.message = prompt
    store.run.metadata.update(runtime_completion_basis="receipts", runtime_completion_mode="auto")
    store.declare_goals(kind="read")
    store.review_missing = followup
    output = "未确认发送或对方收到。" if followup else "已读取合成联系人会话名单。"
    from app.domain.task_lifecycle.agent_runtime_contract import (
        goal_evidence_snapshot,
        validate_goal_review,
    )
    from app.domain.task_lifecycle.goal_review_models import review_obligations

    contract = store.run.metadata["runtime_goal_contract"]
    snapshot = goal_evidence_snapshot(contract, rows, output, [])
    evidence_id = snapshot["evidence"][0]["evidence_id"]
    store.reviews = [{
        "goals": [
            {**{k: item[k] for k in ("goal_id", "source_id", "source", "kind")},
             "status": "unmet" if followup else "satisfied",
             "evidence_ids": [] if followup else [evidence_id],
             "reason": "目录查询完成，但未包含实际出站与收件证据" if followup else "正规目录返回所查联系人"}
            for item in review_obligations(contract, [])
        ],
        "violations": [], "uncovered_sources": [], "feedback": "继续核对原始目标",
    }]
    if not followup:
        # A replay cannot claim the original directory query by stripping the
        # host tool receipt; a write cannot be proved by a real directory read.
        raw = copy.deepcopy(store.reviews[0])
        damaged = copy.deepcopy(rows)
        damaged[0]["receipt"]["tool_calls"] = []
        incomplete = goal_evidence_snapshot(contract, damaged, output, [])
        assert validate_goal_review(raw, contract, incomplete, output)[1]
        forged_write = copy.deepcopy(raw)
        forged_write["goals"][0]["kind"] = "write"
        assert validate_goal_review(forged_write, contract, snapshot, output)[1]
    transport = Transport(store, completed(output))
    invoke, _ = setup_runtime
    final = asyncio.run(invoke(store, transport, completion_mode="auto", runtime_config={"completion_basis": "receipts"}))
    assert len(final["tool_calls"]) == 1
    assert final["business_completed"] is (not followup), repr(final.get("goal_coverage"))
    assert len(transport.inputs) == 1
    assert adapter[1] == []
    if followup:
        assert not final["goal_coverage"]["completed"]
        assert store.run.status != "completed"


@pytest.mark.parametrize("action", ["chats", "groups"])
def test_directory_access_wait_ends_before_worker_and_never_resumes_read(monkeypatch, action):
    from threading import Event
    from time import monotonic
    from unittest.mock import Mock

    from app.application import wechat_local_db as db
    from app.application.tool_execution_deadline import invocation_deadline

    monkeypatch.setattr("app.utils.deployment.is_desktop_mode", lambda: True)
    monkeypatch.setattr(db, "_load_keys", lambda: {"synthetic": "fixture"})
    monkeypatch.setattr(db, "_resolve_root", lambda *_: pytest.fail("must not start a late read"))
    release = Event()
    scan = Mock(side_effect=lambda: release.wait(5))
    monkeypatch.setattr(db, "_candidate_roots", scan)
    try:
        with invocation_deadline(monotonic() + 0.5):
            result = run_tool_sync(action, {"q": "合成"}, {"user_id": "synthetic-owner"})
        with pytest.raises(TimeoutError):
            db._discover(0.05)
    finally:
        release.set()
    scan.assert_called_once()
    assert result["error_code"] == "wechat_directory_timeout" and not result["retryable"]
    assert not execution_result_requires_reconciliation(result)
    monkeypatch.setattr(db, "_candidate_roots", Mock(side_effect=PermissionError))
    denied = run_tool_sync(action, {}, {"user_id": "synthetic-owner"})
    assert denied["error_code"] == "wechat_directory_denied" and not denied["success"]
