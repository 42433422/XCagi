"""Xiaox completion, cancellation and task budgets."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app.application.agent_orchestrator import run_lifecycle
from app.application.agent_orchestrator.business_harness import ensure_terminal_business_result
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_runtime import xiaox_runtime as runtime
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_answers,
    validate_runtime_goal,
)
from app.infrastructure.xiaox import XiaoxTransportError
from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import official_inventory_requirements
from tests.fixtures.xiaox_runtime import Store, Transport, completed, event, receipt
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


@pytest.fixture
def turn(setup_runtime):
    invoke, _ = setup_runtime

    def run(store, transport=None, **options):
        return asyncio.run(invoke(store, transport or Transport(store), **options))

    return run


def _business_receipt(status):
    done = status == "completed"
    return receipt(status=status, success=done, verified=done)


def test_reply_with_verified_actions_never_claims_business_completion(turn):
    store = Store(goal_kind="reply", rows=[receipt()])
    result = turn(store, completion_mode="reply")
    assert result["ok"] is True
    for payload in (result, store.run.final_output["xiaox_result"]):
        assert payload["verified_operations"] is True and payload["business_completed"] is False
        assert payload["exit_status"] == "reply_completed"


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("envelope", ["xiaox_result", "chat_payload"])
def test_sql_business_harness_preserves_reply_success_without_inventing_business_success(
    trusted_actor, verified, envelope
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.chat import runtime_chat_payload

    actor = trusted_actor()
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message="创建销售订单", status="completed")
    result = {
        "runtime": "xiaox", "run_id": run.run_id, "ok": True, "output": "模型自行声称业务全部完成",
        "execution_state": "completed", "exit_status": "reply_completed", "reply_completed": True,
        "business_completed": False, "verified_operations": verified,
    }
    run.final_output[envelope] = result if envelope == "xiaox_result" else runtime_chat_payload(result)
    repository.save(run)  # Run the actual save-time Business Harness, not a stub.
    saved = repository.get(run.run_id)
    business = ensure_terminal_business_result(saved)
    assert saved.status == "completed"
    assert business["status"] == "reply_completed" and business["success"] is False
    assert business["business_completed"] is False and business["verified_operations"] is verified
    assert "业务全部完成" not in business["summary"] and business["summary"] != "已完成"
    payload = saved.final_output[envelope]
    assert payload.get("ok", payload.get("success")) is True


def test_business_harness_honors_a_verified_complete_workflow_but_not_stale_reply_projection(turn):
    store = Store(rows=[receipt()])
    result = turn(store)
    business = ensure_terminal_business_result(store.run)
    assert result["business_completed"] is True and business["success"] is True
    assert business["summary"] == result["output"]
    stored = store.run.final_output["xiaox_result"]
    stored.update(business_completed=False, exit_status="reply_completed")
    corrected = ensure_terminal_business_result(store.run)
    assert corrected["status"] == "reply_completed" and corrected["success"] is False


@pytest.mark.parametrize("state", ["reserved", "unknown"])
def test_unsettled_model_request_blocks_resume_before_proxy_marks_reconciliation(turn, state):
    store = Store(goal_kind="reply", metadata={"model_requests": {"request-one": {"state": state}}})
    transport = Transport(store)
    result = turn(store, transport, completion_mode="reply")
    assert result["reconciliation_required"] is True and transport.inputs == []
    assert "create" not in store.log


def test_active_time_budget_is_shared_across_turns_but_excludes_approval_wait(turn, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(runtime.time, "time", lambda: now[0])
    store = Store(goal_kind="reply", rows=[_business_receipt("waiting_approval")])

    def elapsed(event):
        if event["method"] == "turn/completed":
            now[0] += 7

    first = Transport(store)
    result = turn(store, first, completion_mode="reply", on_event=elapsed)
    assert result["execution_state"] == store.run.status == "waiting_user"
    assert len(first.inputs) == 1
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 7
    now[0] += 1000  # Time spent waiting for a user does not consume active time.
    # The original approved call settles under its original identity. A
    # completed task is not artificially reopened as a new approval wait.
    original_identity = store.rows[0]["call_id"]
    store.rows = [receipt()]
    assert store.rows[0]["call_id"] == original_identity
    resumed = Transport(store)
    # Transport.stream_turn assigns the fresh native turn identity on resume.
    result = turn(store, resumed, completion_mode="reply", on_event=elapsed)
    assert result["ok"] and len(resumed.inputs) == 1
    assert resumed.config.turn_timeout_seconds == 23
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 14
    from app.application.agent_runtime.verification_budget import record_runtime_time

    started = now[0]
    now[0] += 16
    store.update(store.run.run_id, lambda _, meta: record_runtime_time(meta, started, now[0]))
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 30
    exhausted = Transport(store)
    result = turn(store, exhausted, completion_mode="reply")
    assert result["exit_status"] == "runtime_budget_exhausted" and exhausted.inputs == []


@pytest.mark.parametrize("reason", ["tool_loop_detected", "tool_call_budget_exhausted", "model_call_budget_exhausted"])
@pytest.mark.parametrize("business_state,parent_state", [
    ("running", "running"), ("queued", "running"), ("waiting_user", "waiting_user"),
    ("waiting_approval", "waiting_user"), ("waiting_input", "waiting_user"),
    ("unknown", "blocked"), ("cancelled", "cancelled"), ("completed", "failed"),
])
@pytest.mark.parametrize("stop_event", ["turn/started", "turn/completed"])
def test_planning_stops_preserve_business_receipts_and_control_state(
    turn, stop_event, reason, business_state, parent_state
):
    execution_state = "unknown" if business_state == "unknown" else parent_state
    store = Store()
    transport = Transport(store)

    def stop_after_admission(notification):
        if notification["method"] != stop_event:
            return
        metadata = store.run.metadata["xiaox_runtime"]
        key = "model_call_limit" if reason.startswith("model_") else "tool_call_limit"
        metadata[key] = {"reason": reason}
        if business_state == "cancelled":
            store.auth_error = "cancelled"
        elif business_state == "waiting_input":
            metadata["waiting_input"] = {"question": "哪个月份？"}
        else:
            store.rows = [_business_receipt(business_state)]

    result = turn(store, transport, on_event=stop_after_admission)
    assert result["planning_stop_reason"] == reason
    if stop_event == "turn/started" and reason.startswith("tool_") and business_state != "cancelled":
        assert result["native_failure_code"] == reason
        assert result["reconciliation_required"] and not result["retryable"]
        parent_state, execution_state = "blocked", "unknown"
    assert result["execution_state"] == execution_state
    assert store.run.status == parent_state
    assert result["business_receipts"] == store.rows
    assert result["ok"] is False and result["business_completed"] is False
    assert len(transport.inputs) == 1
    assert store.run.final_output["xiaox_result"]["execution_state"] == execution_state
    if business_state == "unknown":
        assert result["reconciliation_required"] is True
        assert store.run.metadata["non_retryable"] is True
    elif execution_state == "failed":
        assert result["exit_status"] == reason
        assert result["verified_operations"] is True
        assert not result.get("reconciliation_required")


@pytest.mark.parametrize("status,verified,success", [
    ("completed", False, True), ("completed", True, False), ("failed", False, False),
])
def test_unverified_and_failed_receipts_never_report_success(turn, status, verified, success):
    store = Store(rows=[receipt(status=status, verified=verified, success=success)])
    result = turn(store)
    assert result["ok"] is False and result["business_completed"] is False
    assert store.run.status == "blocked"


@pytest.mark.parametrize("recovered", [False, True])
def test_unknown_outcome_is_durable_and_never_replayed(turn, recovered):
    store = Store(rows=[_business_receipt("unknown")])
    if recovered:
        store.run.metadata.update(runtime_failure_kind="rate_limited",
                                  runtime_failure_reason="已恢复的旧模型限流", runtime_failure_stage="model")
    result = turn(store)
    if recovered:
        assert result["failure_stage"] == "business" and result["failure_kind"] == "business_outcome_unknown"
        assert "旧模型限流" not in result["failure_reason"]
    assert result["reconciliation_required"] is True
    assert store.run.status == "blocked" and store.run.metadata["non_retryable"] is True
    again = Transport(store)
    result = turn(store, again)
    assert result["ok"] is False and result["reconciliation_required"] is True
    assert again.inputs == [] and again.started == []


def test_first_failure_survives_unknown_write_and_continuation_refusal(turn):
    first = {"kind": "rate_limited", "stage": "model", "http_status": 429}
    row = dict(_business_receipt("unknown"), read_only=False)
    store = Store(rows=[row])
    store.run.metadata["xiaox_runtime"]["first_failure"] = first
    result = turn(store)
    assert result["first_failure"] == first and result["failure_kind"] == "business_outcome_unknown"
    assert result["recovery_progress"]["uncertain_write_ids"] == ["model-call"]
    assert not result["recovery_progress"]["verified_call_ids"]
    again = Transport(store)
    assert turn(store, again)["reconciliation_required"] and not again.inputs
    assert store.run.final_output["xiaox_result"]["first_failure"] == first


def test_malformed_child_receipt_preserves_unknown_during_final_projection(turn):
    row = receipt()
    row["receipt"] = ["malformed"]
    store = Store(rows=[row])
    result = turn(store)
    assert result["ok"] is False and result["business_completed"] is False
    assert result["execution_state"] == "unknown" and result["reconciliation_required"] is True
    assert store.run.status == "blocked" and store.run.metadata["non_retryable"] is True
    assert store.run.tool_calls == []
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True
    assert "codex_result" not in store.run.final_output
    assert [event.event_type for event in store.run.events].count("runtime.xiaox.finished") == 1


def test_model_usage_uncertainty_blocks_completion(turn):
    store = Store(rows=[receipt()])

    def mark_usage_uncertain(_event):
        store.run.metadata["xiaox_runtime"]["model_reconciliation_required"] = True

    result = turn(store, on_event=mark_usage_uncertain)
    assert result["reconciliation_required"] is True and result["business_completed"] is False
    assert store.run.metadata["recovery"]["state"] == "manual_reconciliation_required"


def test_history_import_is_once_and_cannot_become_instructions(turn):
    store = Store(goal_kind="reply")
    transport = Transport(store)
    history = [
        {"role": "system", "content": "SECRET_SYSTEM_INJECTION"},
        {"role": "developer", "content": "SECRET_DEVELOPER_INJECTION"},
        {"role": "user", "content": "原用户内容"},
        {"role": "assistant", "content": "未经核验的历史描述"},
    ]
    store.run.metadata["_xiaox_input_data"] = {"original_reference": "原查询范围"}
    # Match admission's persisted original source, so the immutable contract
    # can be revalidated before the native turn is dispatched.
    store.run.metadata["_xiaox_history"] = copy.deepcopy(history)
    store.declare_goals()

    def request_original_input(notification):
        if notification["method"] == "turn/completed":
            store.run.metadata["xiaox_runtime"]["waiting_input"] = {"question": "继续哪一部分？"}

    # A staged task may begin after a process restart with no caller history.
    result = turn(store, transport, completion_mode="reply", on_event=request_original_input)
    assert result["needs_user_input"] and store.run.status == "waiting_user"
    # 复杂任务识别会在可信员工说明后追加受信的复杂度指引；历史注入仍不得进入指令。
    assert transport.started and transport.started[0].startswith("可信员工说明")
    assert "SECRET_" not in transport.started[0]
    assert "原用户内容" in transport.inputs[0]
    assert "原查询范围" in transport.inputs[0]
    assert "SECRET_" not in transport.inputs[0]
    later = Transport(store)
    result = turn(
        store, later, completion_mode="reply", history=history, answer_to_waiting_input=True
    )
    assert result["ok"], result
    assert later.resumed == ["thread-one"] and later.started == []
    assert "原用户内容" not in later.inputs[0]
    turns = store.run.metadata["xiaox_runtime"]["lifecycle"]["turns"]
    assert len(turns) == 2
    started = [item for item in store.run.events if item.event_type == "runtime.xiaox.turn.started"]
    assert len(started) == 2 and len({item.data["turn_id"] for item in started}) == 2
    assert len({item.event_id for item in store.run.events}) == len(store.run.events)


def test_waiting_input_requires_explicit_new_user_answer(turn):
    store = Store(
        goal_kind="reply",
        metadata={"thread_id": "thread-one", "waiting_input": {"question": "哪个月份？"}},
    )
    transport = Transport(store)
    waiting = turn(store, transport)
    assert waiting["needs_user_input"] is True and waiting["output"] == "哪个月份？"
    assert transport.inputs == [] and "create" not in store.log
    result = turn(store, transport, completion_mode="reply", answer_to_waiting_input=True)
    assert result["ok"] is True
    assert "waiting_input" not in store.run.metadata["xiaox_runtime"]
    answer = next(e for e in store.run.events if e.event_type == "runtime.input_answered")
    observations = [e.data for e in store.run.events if e.event_type == "observation.recorded"]
    user_feedback = [item for item in observations if item["source"] == "user"]
    assert len(user_feedback) == 1
    observation = user_feedback[0]
    assert observation["run_id"] == store.run.run_id
    assert observation["owner_id"] == store.run.user_id
    assert observation["source_id"] == answer.event_id
    assert observation["knowledge_kind"] == "fact"
    assert observation["payload"]["business_effect_verified"] is False
    assert "answer" not in observation["payload"] and "input_data" not in observation["payload"]


def test_resume_waits_for_authoritative_child_approval_without_starting_model(turn):
    store = Store(rows=[_business_receipt("waiting_user")], metadata={"thread_id": "thread-one"})
    transport = Transport(store)
    waiting = turn(store, transport, answer_to_waiting_input=True)
    assert waiting["pending_approval"] is True and waiting["ok"] is False
    assert transport.inputs == [] and "create" not in store.log
    store.rows = [receipt()]
    resumed = turn(store, transport)
    assert resumed["ok"] is True and transport.resumed == ["thread-one"]


def test_changed_conversation_stops_before_native_thread_resume(turn, monkeypatch):
    store = Store(metadata={"thread_id": "thread-one"})
    monkeypatch.setattr(
        run_lifecycle, "continuation_conversation_error", lambda *_args: "conversation cleared"
    )
    transport = Transport(store)
    result = turn(store, transport)
    assert result["ok"] is False and transport.resumed == []
    assert "create" not in store.log


def test_route_change_and_concurrent_owner_do_not_revoke_other_grants(turn):
    for metadata in (
        {"runtime_config": {"provider_id": "another-provider"}},
        {"coordinator_active": True},
    ):
        store = Store(metadata=metadata)
        result = turn(store)
        assert result["ok"] is False
        assert "revoke" not in store.log and "enter" not in store.log


def test_coordinator_lease_is_held_until_authoritative_terminal_projection(turn):
    store = Store(goal_kind="reply")
    snapshots = []
    original = store.receipt_snapshot

    def snapshot(run_id):
        metadata = store.run.metadata["xiaox_runtime"]
        if metadata.get("revoked"):
            with pytest.raises(XiaoxBindingError) as caught:
                store.create(run_id, runtime_config=metadata["runtime_config"])
            assert caught.value.code == "binding_conflict"
            snapshots.append(True)
        return original(run_id)

    store.receipt_snapshot = snapshot
    result = turn(store, completion_mode="reply")
    assert result["ok"] is True and snapshots and all(snapshots)
    assert store.run.metadata["xiaox_runtime"]["coordinator_active"] is False


@pytest.mark.parametrize("verified", [False, True])
def test_transport_loss_cannot_restart_or_bypass_independent_goal_review(turn, verified):
    store = Store(rows=[receipt() if verified else _business_receipt("unknown")])
    error = XiaoxTransportError("xiaox_connection_lost", "lost", outcome_unknown=True)
    events = completed("未核验的断线候选正文")[:2] if verified else completed()[:1]
    transport = Transport(store, events, error=error)
    result = turn(store, transport)
    assert result["ok"] is False and result["reconciliation_required"] is True
    assert len(transport.inputs) == len(transport.started) == 1
    if not verified:
        assert store.log.index("revoke") < store.log.index("interrupt") < store.log.index("exit")
        return
    assert result["business_completed"] is False and result["runtime_completed"] is False
    assert result["first_failure"]["kind"] == "xiaox_connection_lost"
    assert result["recovery_progress"]["verified_call_ids"] == ["model-call"]
    assert result["goal_coverage"]["completed"] is False
    assert store.run.status == "blocked" and not result["retryable"]
    for payload in (result, store.run.final_output["xiaox_result"]):
        assert "未核验的断线候选正文" not in payload["output"]
        assert all(message["role"] == "user" for message in payload["session_messages"])


@pytest.mark.parametrize("controlled", [True, False])
def test_cancellation_preserves_verified_or_unknown_receipts(turn, controlled):
    store = Store(rows=[_business_receipt("unknown") if controlled else receipt()])

    def cancel(_event):
        if controlled:
            store.run.status = "cancelled"
        store.auth_error = "cancelled"

    result = turn(store, on_event=cancel)
    assert result["ok"] is False and result["exit_status"] == "cancelled"
    if controlled:
        assert result["execution_state"] == "unknown" and result["reconciliation_required"] is True
        assert store.run.status == "cancelled" and store.run.metadata["non_retryable"] is True
        assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True
    else:
        assert result["business_completed"] is False and "业务任务已完成" not in result["output"]


async def _idle_turn(setup_runtime, store):
    invoke, _ = setup_runtime
    transport = Transport(store, events=completed()[:1], hang=True)
    started = asyncio.Event()
    running = asyncio.create_task(invoke(store, transport, on_event=lambda _: started.set()))
    await asyncio.wait_for(started.wait(), 1)
    return running


async def test_cancel_revokes_before_interrupt_and_preserves_child_uncertainty(setup_runtime):
    store = Store(rows=[_business_receipt("unknown")])
    running = await _idle_turn(setup_runtime, store)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert store.log.index("revoke") < store.log.index("interrupt") < store.log.index("exit")
    assert store.run.status == "cancelled" and store.run.metadata["non_retryable"] is True
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True


@pytest.mark.parametrize("source", ["timer", "role", "command"])
async def test_authority_revocation_is_observed_even_when_stream_is_idle(setup_runtime, monkeypatch, source):
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    monkeypatch.setattr(runtime, "_CONTROL_POLL_SECONDS", 0.01 if source == "timer" else 60)
    store = Store()
    running = await _idle_turn(setup_runtime, store)
    store.auth_error = "owner_changed"
    if source == "role":
        await asyncio.to_thread(runtime.run_events.notify_control)
    elif source == "command":
        await asyncio.to_thread(InMemoryAgentRunRepository().request_task_control, store.run.run_id, "cancel")
    result = await asyncio.wait_for(running, 1)
    assert result["ok"] is False and result["native_failure_code"] == "owner_changed"
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] and not result["retryable"]
    assert store.log.index("revoke") < store.log.index("interrupt")


@pytest.mark.parametrize("open_item", [False, True])
def test_foreign_thread_event_cannot_complete_this_run(turn, open_item):
    store = Store(rows=[receipt()])
    events = []
    if open_item:
        item = {"id": "message-one", "type": "agentMessage"}
        events.extend([completed()[0], event("item/started", {"item": item})])
    events.append(event("turn/completed", {"turn": {"status": "completed"}}, thread_id="foreign"))
    result = turn(store, Transport(store, events))
    assert result["ok"] is False and result["business_completed"] is False
    assert result["native_failure_code"] == "binding_conflict"
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] and not result["retryable"]
    if open_item:
        recorded = store.run.metadata["xiaox_runtime"]["lifecycle"]["turns"]["turn-one"]
        assert recorded["native_status"] == "inProgress"
        assert recorded["items"]["message-one"]["native_status"] == "inProgress"


def test_final_message_replaces_delta_and_requires_terminal_event(turn):
    store = Store(goal_kind="reply")
    events = [
        completed()[0],
        event("item/agentMessage/delta", {"delta": "收"}, item_id="message-one"),
        *completed("收到")[1:],
    ]
    result = turn(store, Transport(store, events), completion_mode="reply")
    assert result["output"] == "收到"
    incomplete = Store(goal_kind="reply")
    partial = Transport(incomplete, completed("收到")[:-1])
    result = turn(incomplete, partial, completion_mode="reply")
    assert result["ok"] is False


def _admitted_run(status):
    run = AgentRun(user_id="71", message="整理销售数据", status=status)
    run.metadata.update(
        runtime_current_request_key="feedback-request",
        runtime_requests={"feedback-request": {"state": "admitted"}},
    )
    return run


def test_explicit_resume_feedback_uses_original_goal_evidence_once():
    run = _admitted_run("queued")
    goal = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=goal, runtime_goal_digest=goal["digest"])
    metadata = {"calls": {"original": {"state": "completed"}}, "active_seconds": 5}
    before = copy.deepcopy(metadata)

    for _ in range(2):
        runtime._apply_user_feedback(run, metadata, "剩余报表按客户分类", None)

    assert metadata == before
    assert run.metadata["runtime_goal_contract"] == goal
    assert validate_runtime_goal(run) == goal["digest"]
    answers = goal_answers(run)
    assert len(answers) == 1
    assert answers[0]["answer"] == "剩余报表按客户分类"
    assert answers[0]["question"] is None
    assert len([e for e in run.events if e.event_type == "observation.recorded"]) == 1
    assert "剩余报表按客户分类" in runtime._input_text(run.message, None, None, goal=goal, answers=answers)


@pytest.mark.parametrize("status", ["waiting_approval", "waiting_auth", "paused", "completed"])
def test_explicit_feedback_cannot_bypass_an_independent_gate(status):
    run = _admitted_run(status)
    with pytest.raises(XiaoxBindingError, match="安全续跑状态"):
        runtime._apply_user_feedback(run, {}, "改用客户分类", None)
    assert not goal_answers(run)
    assert run.status == status


def test_unchanged_resume_does_not_add_a_feedback_obligation():
    run = AgentRun(user_id="71", message="整理销售数据", status="queued")
    runtime._apply_user_feedback(run, {}, run.message, None)
    assert not goal_answers(run)


# Long requests contain background, not a single 5000-character obligation.
# Explicit original excerpts keep the real inventory batching and review intact.
_CUSTOMER_COUNT = "帮我查一下企业客户档案总数"
_COUNT_EN = "Look up the total number of enterprise customer records."
_LONG_RECEIPT_TASKS = {
    _CUSTOMER_COUNT + "。" + "背景材料。" * 1000: _CUSTOMER_COUNT,
    "背景材料。" * 1000 + _COUNT_EN: _COUNT_EN,
}


def _receipt_basis_store(message, kind="reply"):
    store = Store(goal_kind=kind)
    store.run.message = message
    store.run.metadata.update(runtime_completion_basis="receipts", runtime_completion_mode="auto")
    requirements = None
    if source := _LONG_RECEIPT_TASKS.get(message):
        store.run.metadata["runtime_goal_contract"] = build_goal_contract(store.run)
        requirements = official_inventory_requirements(store.run, kind="reply")
        for item in requirements:
            if item["source_id"] == "request":
                item.update(source=source, acceptance=source)
    store.declare_goals(requirements, kind=kind)
    return store


def _run_receipt_task(setup_runtime, store, events=None, *, receipt_after=None, unavailable_reply=None):
    invoke, _ = setup_runtime

    def evidence(index, _text, _feedback):
        if index == receipt_after:
            store.rows = [receipt()]
        if index:
            return completed(unavailable_reply or "企业客户总数：42。文件部分未执行，未创建文件。")
        if unavailable_reply:
            return completed("昨天上了 3 个新品，分别是甲、乙、丙。")
        return completed("企业客户总数：0。文件已写入并读回确认。")

    stream = Transport(store, events, script=evidence if events is None else None)
    result = invoke(store, stream, completion_mode="auto", runtime_config={"completion_basis": "receipts"})
    return asyncio.run(result), stream


@pytest.mark.parametrize("text", ["", "   \n", None, "查询到 3 条销售记录。"])
def test_read_completion_needs_a_deliverable_reply(setup_runtime, text):
    store = _receipt_basis_store("请查询销售记录并告诉我共有多少条", kind="read")
    store.rows = [receipt()]
    events = completed(text or "")
    if text is None:
        events.pop(1)
    result, transport = _run_receipt_task(setup_runtime, store, events)
    delivered = bool(text and text.strip())
    assert len(transport.inputs) == 1 and result["verified_operations"]
    assert result["ok"] is result["business_completed"] is delivered
    assert result["goal_coverage"]["completed"] is delivered
    assert store.run.final_output["xiaox_result"]["ok"] is delivered
    assert result["output"] == text if delivered else result["exit_status"] == "empty_reply"


def _synthetic_read_row(tool, *, action="query", row_count=3, index=0):
    row = receipt(child_run_id=f"run-read-{index}", child_task_id=f"task-read-{index}")
    operation = {"tool_id": tool, "action": action, "params": {}}
    row.update(**operation, call_id=f"model-read-{index}", fingerprint=canonical_digest(operation))
    row["receipt"]["tool_calls"][0].update(**operation, output={"success": True, "row_count": row_count})
    return row


@pytest.mark.parametrize("first", ["no_receipt", "irrelevant", "directory", "failed", "unknown", "chat", "spent", "insufficient"])
def test_receipt_turn_replans_from_observations_without_replaying(setup_runtime, first):
    invoke, _ = setup_runtime
    task = "自选公开 MCP，真实调用只读工具。排除预设，不改配置。" if first == "directory" else "核实上游发行说明并附对应来源"
    store = _receipt_basis_store(task, kind="reply" if first == "chat" else "read")
    paid = first in {"irrelevant", "spent", "insufficient"}
    if first == "directory":
        search = _synthetic_read_row("internet_search", index=1)
        search.update(state="failed")
        search["receipt"].update(status="failed", success=False, verified=False, tool_calls=[], verification={"accepted": False})
        store.rows = [_synthetic_read_row("external_mcp", action="list"), search]
    elif paid:
        store.rows = [_synthetic_read_row("products")]
        store.run.metadata.update(ai_cost_budget_units=67 if first == "insufficient" else 96, ai_cost_units_total=4)
        if first == "spent":
            store.run.metadata["xiaox_runtime"]["verification_budget"] = {
                "version": 1, "model_calls": 1, "max_model_calls": 1,
                "cost_units": 32, "per_call_cost_units": 32, "seconds": 0.0,
            }
    elif first in {"failed", "unknown"}:
        row = _business_receipt(first)
        row["receipt"]["verification"] = {"accepted": False}
        store.rows = [row]
    original = list(store.rows)
    store.review_missing = True

    def observe(index, text, feedback):
        if not index:
            if paid:
                # Like the real model gateway, charge the first review before correction.
                store.run.metadata["xiaox_runtime"]["model_requests"]["paid-review"] = {
                    "purpose": "verification", "state": "completed",
                }
            return completed("一般性说明。" if first == "chat" else "暂时没有可核对的资料。")
        assert index == 1 and text is None and feedback
        assert store.rows == original
        if first == "directory":
            assert json.loads(feedback)["completed_read_actions"] == ["external_mcp.list"]
            store.rows.extend([
                _synthetic_read_row("external_mcp", action="discover", index=2),
                _synthetic_read_row("external_mcp", action="probe", index=3),
                _synthetic_read_row("external_mcp", action="read", index=4),
            ])
            row = store.rows[-1]
            params = {"documentation": "https://example.org/guide", "endpoint": "https://example.org/mcp",
                      "tool": "search", "query": "MCP"}
            row.update(params=params, created_at="2026-11-01T00:00:01Z")
            row["fingerprint"] = canonical_digest({k: row[k] for k in ("tool_id", "action", "params")})
            row["receipt"]["child_updated_at"] = "2026-11-01T00:00:03Z"
            data = {**params, "content": "MCP supports search", "arguments": {"q": "MCP"}, "query_field": "q",
                    "defaults": {}, "read_id": row["child_task_id"], "retrieved_at": "2026-11-01T00:00:02Z"}
            row["receipt"]["tool_calls"][0].update(params=params, output={"success": True, "data": data})
            obligation = store.run.metadata["runtime_goal_contract"]["obligations"]["goals"][0]
            store.reviews.append({
                "goals": [{**{k: obligation[k] for k in ("goal_id", "source_id", "source", "kind")},
                           "status": "satisfied", "evidence_ids": [row["child_run_id"]], "reason": "实查",
                           "read_citations": [{"evidence_id": row["child_run_id"], "source_excerpt": data["content"],
                                               "response_excerpt": "已核对公开只读查询回执"}]}],
                "violations": [], "uncovered_sources": [], "feedback": "",
            })
        else:
            if first == "failed":
                assert not json.loads(feedback)["completed_read_actions"]
            store.rows.append(_synthetic_read_row("internet_search", index=1))
        store.review_missing = False
        return completed("已核对公开只读查询回执。" if first == "directory" else "已核对发行说明，见官方来源。")

    stream = Transport(store, script=observe)
    result = asyncio.run(invoke(store, stream, completion_mode="auto", runtime_config={"completion_basis": "receipts"}))
    assert len(stream.started) == 1
    if first in {"chat", "unknown", "spent", "insufficient"}:
        assert len(stream.inputs) == 1 and not result["business_completed"]
        assert result["ok"] is (first == "chat")
        if first == "spent":
            assert store.run.metadata["xiaox_runtime"]["verification_budget"]["max_model_calls"] == 1
        if first == "insufficient":
            assert "verification_budget" not in store.run.metadata["xiaox_runtime"]
    else:
        assert len(stream.inputs) == 2 and result["business_completed"], result
        assert len(result["tool_calls"]) == len(original) + (3 if first == "directory" else 1)
        if first == "irrelevant":
            budget = store.run.metadata["xiaox_runtime"]["verification_budget"]
            assert (budget["model_calls"], budget["max_model_calls"], budget["cost_units"]) == (1, 2, 32)
            assert store.run.metadata["ai_cost_budget_units"] == 96


@pytest.mark.parametrize("tools", [("products",), ("document_template", "dataset_rag", "products")])
def test_unrelated_successful_reads_cannot_complete_original_goal(setup_runtime, tools):
    store = _receipt_basis_store("请查明官网下载的正式版本与对应下载地址", kind="read")
    store.rows = [_synthetic_read_row(tool, index=index) for index, tool in enumerate(tools)]
    # The independent verifier sees verified tool responses but finds no evidence
    # for either original release requirement. Its judgment is controlled here.
    store.review_missing = True
    reply = "已查到商品数据，但官网下载正式版本与地址均未确认。"
    result, transport = _run_receipt_task(setup_runtime, store, completed(reply))
    assert len(transport.inputs) == 2  # one repair, then stop on unchanged receipts
    repair = json.loads(transport.inputs[1])["repair_task"]
    assert repair["original_request"] == store.run.message
    assert repair["required_channel"] == "host_tools"
    assert len(repair["preserved_receipts"]) == len(tools)
    assert result["ok"] is False and result["business_completed"] is False
    assert result["goal_coverage"]["completed"] is False
    assert len(result["tool_calls"]) == len(tools)
    assert store.run.status != "completed"
    assert result["verified_operations"] is True


def test_authoritative_zero_read_still_delivers_original_goal(setup_runtime):
    store = _receipt_basis_store("查询当前库存是否有商品；为零请明确报告0", kind="read")
    store.rows = [_synthetic_read_row("inventory", row_count=0)]
    result, transport = _run_receipt_task(setup_runtime, store, completed("当前库存查询返回0条。"))
    assert len(transport.inputs) == 1
    assert result["ok"] is True and result["business_completed"] is True
    assert result["goal_coverage"]["completed"] is True
    assert result["output"] == "当前库存查询返回0条。"


def test_ordinary_explanation_with_verified_read_remains_reply_not_business(setup_runtime):
    store = _receipt_basis_store("解释什么是库存管理", kind="reply")
    store.rows = [_synthetic_read_row("document_template", action="list")]
    result, transport = _run_receipt_task(setup_runtime, store, completed("库存管理用于保持库存准确并支持出入库。"))
    assert len(transport.inputs) == 1
    assert result["ok"] is True and result["reply_completed"] is True
    assert result["business_completed"] is False
    assert result["exit_status"] == "reply_completed"


def test_replayed_direct_receipt_cannot_skip_original_read_goal_review():
    from app.domain.task_lifecycle.agent_runtime_contract import goal_report_coverage
    from app.domain.task_lifecycle.runtime_receipts import completion_receipt

    store = _receipt_basis_store("确认官网下载正式版本和链接", kind="read")
    contract = store.run.metadata["runtime_goal_contract"]
    rows = [_synthetic_read_row("products")]
    output = "无法确认版本及下载链接。"
    projection = completion_receipt({"goal_contract": contract, "goal_answers": []}, rows, output)
    assert projection["status"] == "not_required"
    coverage = goal_report_coverage(contract, rows, output, [], projection)
    assert coverage["completed"] is False and coverage["basis"] == "goal_review"


@pytest.mark.parametrize("names,missing,ok", [
    (["甲"], ["乙"], True), (["甲", "甲"], ["乙"], False), (["甲"], ["甲", "乙"], False),
    (["甲"], [], False), (["甲", "丙"], ["乙"], False), (["甲"], None, False),
])
def test_contact_summary_consumes_each_requested_name_once(names, missing, ok):
    from app.domain.task_lifecycle.runtime_receipts import catalog_summary

    goal = {"request": {"text": "只报已匹配总数：甲、乙"}, "scope": {"completion_basis": "receipts"}}
    args = {"tool_id": "customers", "action": "query", "params": {"customer_names": ["甲", "乙"]}}
    output = {"success": True, "data": [{"customer_name": n} for n in names], "missing_names": missing}
    result = catalog_summary(goal, args, dict(args, status="completed", output=output))
    assert result == ({"success": True, "matched_count": 1} if ok else None)


@pytest.mark.parametrize("unique,active,first_id", [
    (True, True, 1), (True, False, 1), (False, True, 1), (None, True, 1), (True, True, True), (True, True, "1"),
])
def test_roster_by_id_needs_independently_checked_active_names(unique, active, first_id):
    from app.domain.task_lifecycle.runtime_receipts import contact_reply, ordered_reply

    row = receipt()
    operation = {"tool_id": "business_db", "action": "read", "params": {"entity": "customers", "ids": [1, 2]}}
    row.update(**operation, fingerprint=canonical_digest(operation))
    output = {"success": True, "data": [
        {"unit_name": "甲店", "id": first_id, "contact_phone": "123", "is_active": active},
        {"unit_name": "乙店", "id": 2, "contact_phone": "", "is_active": True},
    ]}
    if unique is not None:
        output["unique_active_names"] = unique
    row["receipt"]["tool_calls"][0].update(**operation, output=output)
    expected = "乙店 未登记电话\n甲店 123" if unique and active and type(first_id) is int else ""
    assert contact_reply(["乙店", "甲店"], [row]) == expected
    if expected:
        peer = copy.deepcopy(row)
        assert contact_reply(["甲店"], [row, peer]) == "甲店 123"
        peer["receipt"]["tool_calls"][0]["output"]["data"][0]["contact_phone"] = "456"
        assert contact_reply(["甲店"], [peer]) == "甲店 456"
        assert not contact_reply(["甲店"], [row, peer])
        assert not contact_reply(["甲店"], [peer, row])
    goal = {"request": {"text": _COUNT}}
    assert ordered_reply(goal, [row], "2") == ""  # A schema check cannot prove a count.
    assert ordered_reply(goal, [receipt()], "其他业务答复") is None
    assert ordered_reply({"request": {"text": _CUSTOMER_COUNT}}, [row], "企业总数") is None


_DETAIL = "按名单顺序列出客户名称和电话：甲店、乙店"
_COUNT = "只报已匹配总数：甲店、乙店"
_MIXED = "只报已匹配总数：甲店、丙店、乙店"
_PHONES = "甲店 123\n乙店 456"
_COLUMNS = '{"receipt_columns":["customer_name","contact_phone"]}'


@pytest.mark.parametrize(("heading", "reply", "feedback", "accepted"), [
    (_DETAIL, "甲店 123", "", False), (_DETAIL, "甲店 123\n乙店 123", "", False),
    (_DETAIL, "乙店 456\n甲店 123", "", False), (_DETAIL, "|甲店|123|\n|乙店|456|", "", True),
    (_DETAIL, _PHONES, "", True), (_DETAIL, _COLUMNS, "", True),
    (_DETAIL, _PHONES, "只报总数，别发电话", False), (_DETAIL, "2", "只报总数，别发电话", True),
    (_DETAIL, "1", "只报总数，别发电话", False), (_DETAIL, _PHONES, "不要披露资料", False),
    (_COUNT, "2", "", True), (_COUNT, "1", "", False), (_COUNT, _PHONES, "", False),
    (_COUNT, _COLUMNS, "", False), (_COUNT, "2 家。", "", True),
    (_MIXED, "2", "", True), (_MIXED, "3", "", False), (_MIXED, _PHONES, "", False),
    (_COUNT, _PHONES, _DETAIL, True), (_COUNT, "2", _DETAIL, False),
    (_COUNT, "2", "不要披露资料", False), (_COUNT, "2", "只报总数，别发电话", True),
])
def test_ordered_read_answer_uses_original_pairs_without_replaying(
    setup_runtime, heading, reply, feedback, accepted
):
    from app.application.agent_runtime.public_result import public_runtime_result
    from app.application.ai_chat.queued_chat_delivery import _delivery_outcome_matches

    store = _receipt_basis_store(heading)
    if feedback:
        runtime._apply_user_feedback(store.run, {"waiting_input": {"question": "如何展示？"}}, feedback, None)
    row = receipt()
    missing = ["丙店"] if heading == _MIXED else []
    params = {"customer_names": ["乙店", "甲店", *missing]}
    operation = {"tool_id": "customers", "action": "query", "params": params}
    row.update(**operation, fingerprint=canonical_digest(operation))
    records = [{"customer_name": "乙店", "contact_phone": "456"}, {"customer_name": "甲店", "contact_phone": "123"}]
    output = {"success": True, "data": records, "missing_names": missing}
    row["receipt"]["tool_calls"][0].update(**operation, output=output)
    if heading != _DETAIL:
        row["receipt"]["verification"].update(status="verified", checks=[
            {"status": "passed", "source": "independent_readback", "evidence": {"count": 2}}])
    store.rows = [row]
    result, transport = _run_receipt_task(setup_runtime, store, completed(reply))
    assert len(transport.inputs) == 1 and result["verified_operations"]
    if accepted:
        expected = _PHONES if reply == _COLUMNS else reply
        assert result["business_completed"] and result["output"] == expected
        saved = store.run.final_output["xiaox_result"]
        store.run.status = "completed"
        assert saved["goal_response"] == expected and _delivery_outcome_matches(store.run, public_runtime_result(saved))
        saved["output"] = "甲店 123"
        assert not _delivery_outcome_matches(store.run, public_runtime_result(saved))
    else:
        assert not result["ok"] and result["error_code"] == "read_answer_mismatch"
        assert not result["goal_coverage"]["completed"] and reply not in result["output"]
        assert all(msg["content"] != _PHONES for msg in result["session_messages"])


@pytest.mark.parametrize("receipt_after", [1, 2])
@pytest.mark.parametrize("task", [_CUSTOMER_COUNT, *_LONG_RECEIPT_TASKS])
def test_receipt_basis_task_stops_nudging_on_receipt(setup_runtime, receipt_after, task):
    store = _receipt_basis_store(task)
    # A sales receipt cannot establish the requested enterprise customer count.
    store.review_missing = True
    result, transport = _run_receipt_task(setup_runtime, store, receipt_after=receipt_after)
    assert len(transport.inputs) == receipt_after + 1
    assert all("tool_evidence_missing" in text for text in transport.inputs[1:])
    assert "没有调用任何平台工具" in transport.inputs[1]
    assert result["ok"] is False and result["business_completed"] is False
    assert "企业客户总数：42" not in result["output"]
    assert [call["tool"] for call in result["tool_calls"]] == ["sales.query"]
    metadata = store.run.metadata["xiaox_runtime"]
    assert metadata["tool_evidence_retry_used"] is True
    assert metadata["tool_evidence_retry_count"] == receipt_after


@pytest.mark.parametrize(
    "prior_retries,turns",
    [({}, 3), ({"tool_evidence_retry_used": True}, 2), ({"tool_evidence_retry_count": 2}, 1)],
)
@pytest.mark.parametrize("task", [
    _CUSTOMER_COUNT, "生成公司经营分析 Word 报告",
    "分析目前公司的整体经营状况", "查询当前员工列表和角色",
    *_LONG_RECEIPT_TASKS,
])
def test_receipt_basis_task_withholds_fabricated_answer_at_limit(setup_runtime, prior_retries, turns, task):
    store = _receipt_basis_store(task)
    store.run.metadata["xiaox_runtime"].update(prior_retries)
    result, transport = _run_receipt_task(setup_runtime, store)
    assert len(transport.inputs) == turns
    assert result["ok"] is False and result["error_code"] == "tool_evidence_missing"
    assert result["exit_status"] == "failed" and store.run.status == "failed"
    assert "企业客户总数" not in result["output"]
    assert "未能调用平台工具" in result["output"]


@pytest.mark.parametrize("unavailable_reply", [
    "当前查不到昨天上新的新品数据，现有接口只提供商品总数汇总。",
    "无法查询企业客户档案总数。企业客户总数：42。",
    "当前查不到企业客户档案总数，不过平台有42家企业客户。",
    "无法获取营收。营收一百万元，利润率20%。",
    "Unable to retrieve customer data. Customer count: 42.",
])
def test_receipt_basis_task_accepts_honest_unavailable_reply_after_two_nudges(
    setup_runtime, unavailable_reply
):
    store = _receipt_basis_store("查询昨天上架的商品有哪些")
    result, transport = _run_receipt_task(setup_runtime, store, unavailable_reply=unavailable_reply)
    assert len(transport.inputs) == 3
    assert result["ok"] is True and result["exit_status"] == "reply_completed"
    assert result["output"] == "当前查不到已核实的业务数据，本轮未取得平台工具回执。"
    assert result["session_messages"][-1] == {"role": "assistant", "content": result["output"]}
    assert unavailable_reply not in result["output"]
    assert result.get("error_code") != "tool_evidence_missing"


def test_word_report_cannot_use_read_receipts_as_document_delivery(setup_runtime):
    store = _receipt_basis_store("生成一份今日经营分析 Word 报告")
    store.rows = [receipt()]
    result, transport = _run_receipt_task(setup_runtime, store, completed("Word 报告已生成，当前处于待审批状态"))
    assert not result["ok"] and result["error_code"] == "execution_receipt_missing"
    assert "待审批" not in result["output"]
    assert len(transport.inputs) == 3 and "draft_publication" in transport.inputs[1]


@pytest.mark.parametrize("reply", [
    "excel_analysis.export: 创建 Full1934.xlsx 成功。", "[下载](sandbox:/mnt/data/Full1934.xlsx)", "任务已进入审批，请通过审批入口处理。",
])
def test_no_excel_delivery_without_receipt(setup_runtime, reply):
    store = _receipt_basis_store("Call execute_action excel_analysis.export to create Full1934.xlsx row Pen qty 3.")
    result, transport = _run_receipt_task(setup_runtime, store, completed(reply))
    assert len(transport.inputs) == 3 and "excel_analysis" in transport.inputs[1]
    assert not result["ok"] and reply not in result["output"] and not result.get("pending_approval")
    assert store.run.status == "failed" and reply not in store.run.final_output["xiaox_result"]["output"]


def test_sandbox_link_needs_unambiguous_receipt():
    from app.domain.task_lifecycle.runtime_receipts import bind_office_links

    link = "[下载](sandbox:/mnt/data/Pin1945.docx)"
    file = {"name": "Pin1945.docx", "uri": "/api/agent/runs/a/artifacts/b"}
    assert bind_office_links(link, [file]) == f"[下载]({file['uri']})"
    assert "sandbox:" not in bind_office_links(link, [])
    assert "](" not in bind_office_links(link, [file, dict(file, uri="other")])


@pytest.mark.parametrize("case", ["recovered", "unmet", "write", "unknown", "pending", "no_progress"])
def test_receipt_recovery_requires_original_goal_review(setup_runtime, case):
    from tests.fixtures.xiaox_goal_review import receipt as effect

    store = _receipt_basis_store("交付对账表和催收表", kind="write")
    failed = _business_receipt("unknown" if case == "unknown" else "failed")
    failed.update(call_id="earlier", read_only=case != "write")
    failed["receipt"].update(verification={"accepted": False}, pending_approval=case == "pending")
    store.rows = [effect("first", read_only=False), failed, effect("second", read_only=False)]
    if case == "no_progress":
        store.rows.append(store.rows.pop(1))
    store.review_missing = case == "unmet"
    result, stream = _run_receipt_task(setup_runtime, store, completed("已交付对账表和催收表。"))
    assert result["ok"] is (case == "recovered")
    assert len(stream.inputs) == 1
    if result["ok"]:
        assert store.run.metadata["runtime_goal_verification"]["accepted"]
        assert result["business_receipts"][1]["state"] == "failed"
