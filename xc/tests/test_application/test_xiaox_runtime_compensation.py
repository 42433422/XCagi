"""Native missing-goal repair without a second host-side business execution lane."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import has_blocking_receipt
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.fixtures.xiaox_runtime import Bridge, Store, Transport, completed, receipt
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


def _candidate(setup_runtime, store, text, *, raw=None, **options):
    invoke, _ = setup_runtime
    if raw is not None:
        store.reviews = [copy.deepcopy(raw) for _ in range(3)]
    bridge = Bridge()
    transport = Transport(store, completed(text))
    result = asyncio.run(invoke(store, transport, tool_bridge=bridge, **options))
    return bridge, transport, result


def _missing_write(store, feedback, attempts=3):
    missing = goal(store.run.message, kind="write", status="unmet", evidence_ids=[])
    store.reviews = [review(missing, feedback=feedback)] * attempts


def _sales_write(*, verified=True):
    row = receipt(verified=verified)
    row.update(action="create", read_only=False)
    row["receipt"]["tool_calls"][0]["action"] = "create"
    row["fingerprint"] = canonical_digest({"tool_id": "sales", "action": "create", "params": {}})
    return row


def _sales_store(rows, source, kind):
    store = Store(rows=rows)
    store.run.message = source + "并通知财务复核"
    # declare_goals rebuilds the original contract before binding the inventory.
    store.declare_goals([{"source": source, "kind": kind}, {"source": "通知财务复核", "kind": "write"}])
    return store


def _missing_notification(goal_id):
    return goal("通知财务复核", goal_id=goal_id, kind="write", status="unmet", evidence_ids=[])


def _recovered_review():
    store = Store(rows=[receipt()])
    store.review_missing = True
    store.run.metadata.update(
        runtime_failure_kind="rate_limit", runtime_failure_reason="已恢复的先前限流"
    )
    return store


def test_write_goal_without_any_action_requires_business_action(setup_runtime):
    store = Store(goal_kind="write")
    feedback = "原任务要求的写入尚无任何业务回执。"
    _missing_write(store, feedback)
    public_events = []
    _, transport, result = _candidate(
        setup_runtime, store, "已按要求改好工作簿。", on_event=public_events.append
    )
    assert len(transport.inputs) == 4
    assert [json.loads(item)["feedback"] for item in transport.inputs[1:]] == [feedback] * 3
    assert all(json.loads(item)["remaining_goals"] for item in transport.inputs[1:])
    assert all(json.loads(item)["decomposition_quality"] for item in transport.inputs[1:])
    assert transport.schemas == [None] * 4
    assert sum(event.event_type == "runtime.goal.verified" for event in store.run.events) == 1
    assert result["ok"] is False and result["business_completed"] is False
    assert result["failure_kind"] == "react_no_progress_exhausted"
    assert store.run.status == "blocked"
    assert "已完成" not in repr(public_events)


@pytest.mark.parametrize("previous_read", [False, True])
def test_final_answer_proposal_never_becomes_a_host_tool_call(setup_runtime, previous_read):
    store = Store(rows=[receipt()] if previous_read else [], goal_kind="write")
    _missing_write(store, "需要实际写入。")
    proposal = '{"capability": "employee.execute", "params": {"employee_id": "x"}}'
    bridge, transport, result = _candidate(setup_runtime, store, proposal)
    assert bridge.calls == []
    events = [event.event_type for event in store.run.events]
    assert "runtime.action.proposed" not in events
    assert "runtime.goal.verified" not in events
    assert events.count("runtime.output.quarantined") == len(transport.inputs)
    assert json.loads(transport.inputs[1])["rejected_output_channel"] == "action_proposal"
    assert result["exit_status"] == "react_no_progress_exhausted"
    assert result["ok"] is False
    # Proposals are internal: they must never become the public reply.
    assert "tool_id" not in str(result.get("output") or "")


@pytest.mark.parametrize(
    "boundary",
    [
        "separate_goal",
        "same_goal",
        "unbound_goal",
        "uncovered_write",
        "violation",
        "unverified_write",
    ],
)
def test_compensation_preserves_a_completed_write_and_only_feedbacks_a_clear_missing_goal(
    setup_runtime,
    boundary,
):
    row = _sales_write(verified=boundary != "unverified_write")
    store = _sales_store([row], "建立销售登记", "write")
    completed_goal = goal(
        "建立销售登记", goal_id="registered", kind="write", evidence_ids=[row["child_run_id"]]
    )
    missing_goal = _missing_notification("notify")
    if boundary == "same_goal":
        missing_goal["source"] = completed_goal["source"]
    elif boundary == "unbound_goal":
        missing_goal["source"] = "批准新的付款"
    if boundary == "uncovered_write":
        completed_goal.update(status="unmet", evidence_ids=[])
    raw = review(completed_goal, missing_goal, feedback="保留销售登记，只补财务通知。")
    if boundary == "violation":
        raw["violations"] = ["原权限范围尚未核对"]
    bridge, transport, result = _candidate(setup_runtime, store, "销售登记已保存，财务通知仍待完成。", raw=raw)
    executions = [args for _, name, args in bridge.calls if name == "execute_action"]
    assert executions == []
    if boundary == "separate_goal":
        assert len(transport.inputs) == 4
        feedback = json.loads(transport.inputs[1])
        assert feedback["completed_goal_ids"] == [completed_goal["goal_id"]]
        assert [item["goal_id"] for item in feedback["remaining_goals"]] == [
            missing_goal["goal_id"]
        ]
    else:
        assert len(transport.inputs) == 1
    assert store.rows == [row]
    assert not result["ok"]  # A pending approval is still not a completed write.


@pytest.mark.parametrize("prior_effect", ["none", "read", "write"])
@pytest.mark.parametrize("defect", ["new_goal", "source_id", "evidence"])
def test_invalid_original_gap_stops_before_another_sdk_turn_or_proposal(
    setup_runtime,
    prior_effect,
    defect,
):
    rows = [] if prior_effect == "none" else [_sales_write() if prior_effect == "write" else receipt()]
    store = _sales_store(rows, "整理销售数据", "read" if prior_effect == "none" else prior_effect)
    contract = store.run.metadata["runtime_goal_contract"]
    original = copy.deepcopy(store.rows)
    completed_goals = (
        []
        if not rows
        else [
            goal(
                "整理销售数据",
                goal_id="completed",
                kind=prior_effect,
                evidence_ids=[rows[0]["child_run_id"]],
            )
        ]
    )
    missing = _missing_notification("remaining")
    if defect == "new_goal":
        missing["source"] = "批准新增付款"
    elif defect == "source_id":
        missing["source_id"] = "history"
    else:
        missing["evidence_ids"] = ["another-task-receipt"]
    # Deliberately retain the legacy verifier's needs_work verdict. The host
    # must validate old reports too, even when their digest is internally valid.
    raw = review(*completed_goals, missing, feedback="执行缺失动作。")
    bridge, transport, result = _candidate(setup_runtime, store, "销售核对已完成，等待财务复核。", raw=raw)
    assert len(transport.inputs) == 1 and bridge.calls == []
    assert not result["ok"] and not result["retryable"]
    assert result["exit_status"] == "goal_verification_invalid_gap"
    assert result["verification_state"] == "blocked"
    assert store.run.status == "blocked"
    assert store.rows == original and store.run.metadata["runtime_goal_contract"] == contract
    job = store.run.metadata["runtime_goal_verification_task"]
    assert job["terminal_code"] == "goal_verification_invalid_gap"
    assert [item["goal_id"] for item in job["gaps"]] == [missing["goal_id"]]


@pytest.mark.parametrize(
    ("state", "read_only", "verified", "blocked"),
    [
        ("completed", False, True, True),
        ("completed", None, True, True),
        ("completed", True, False, True),
        ("unknown", True, False, True),
        ("waiting_approval", False, False, True),
        ("failed", True, False, False),
        ("blocked", False, False, True),
    ],
)
def test_write_recovery_preserves_receipt_safety_boundary(state, read_only, verified, blocked):
    row = receipt(status=state, verified=verified, success=state == "completed")
    assert has_blocking_receipt([{**row, "read_only": read_only}]) is blocked


@pytest.mark.parametrize("mode", ["execute", "plan"])
def test_internal_proposal_never_reconstructs_authorization_from_json(setup_runtime, mode):
    store = Store()
    store.run.metadata["runtime_execution_mode"] = mode
    params = {
        "employee_id": "registered-employee",
        "task": store.run.message,
        "input": {"upload_id": "owned-upload"},
    }
    proposal = json.dumps({"capability": "employee.execute", "params": params})
    bridge, transport, result = _candidate(setup_runtime, store, proposal)
    assert bridge.calls == []
    assert transport.schemas == [None] * len(transport.inputs)
    assert result["ok"] is False and result["business_completed"] is False
    assert result["exit_status"] == "react_no_progress_exhausted"
    assert store.rows == []
    assert "owned-upload" not in result["output"]


def test_failed_write_without_no_effect_proof_does_not_resume_execution(setup_runtime):
    operation = {"tool_id": "employee", "action": "execute", "params": {}}
    failed = receipt(status="failed", verified=False, success=False)
    failed.update(**operation, read_only=False, fingerprint=canonical_digest(operation))
    failed["receipt"].update(retryable=True, message="非法 Excel 表格名称：'销售明细表'")
    store = Store(rows=[failed], goal_kind="write")
    _missing_write(store, "需要写入。", attempts=2)
    bridge, transport, result = _candidate(setup_runtime, store, "已改好。")
    assert len(transport.inputs) == 1 and transport.schemas == [None]
    assert not bridge.calls
    assert store.rows == [failed]
    assert "非法 Excel 表格名称" in store.rows[0]["receipt"]["message"]
    assert result["ok"] is False


def test_verified_operations_do_not_satisfy_a_missing_original_goal(setup_runtime):
    invoke, _ = setup_runtime
    store = _recovered_review()
    result = asyncio.run(invoke(store, Transport(store, completed("已全部完成"))))
    assert result["verified_operations"] is True and result["business_completed"] is False
    assert result["exit_status"] == "react_no_progress_exhausted"
    assert "没有新的已核验进展" in result["output"]
    assert all(message["role"] == "user" for message in result["session_messages"])
    assert store.run.status == "blocked"


def test_verifier_feedback_completes_missing_work_in_same_thread(setup_runtime):
    invoke, _ = setup_runtime
    store = _recovered_review()
    original = copy.deepcopy(store.run.metadata["runtime_goal_contract"])

    class CorrectingTransport(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            if not self.inputs:
                assert text and goal_feedback is None
                assert "继续核对原始目标" not in text
            else:
                assert text is None
                assert "继续核对原始目标" in goal_feedback
                # The second SDK turn supplies only the missing read; the first
                # call keeps its original persisted receipt and identity.
                missing = receipt(child_run_id="second-child", child_task_id="second-task")
                missing["call_id"] = "missing-read"
                missing["receipt"]["tool_calls"][0]["call_id"] = "second-child-call"
                missing["params"] = {"query": "remaining-original-records"}
                missing["fingerprint"] = canonical_digest(
                    {"tool_id": "sales", "action": "query", "params": missing["params"]}
                )
                missing["receipt"]["tool_calls"][0]["output"]["row_count"] = 2
                store.rows.append(missing)
                store.review_missing = False
            async for item in super().stream_turn(text, goal_feedback=goal_feedback):
                yield item

    transport = CorrectingTransport(store)
    result = asyncio.run(invoke(store, transport))
    assert result["business_completed"] is True and result["ok"] is True, result
    assert len(transport.inputs) == 2 and len(transport.started) == 1
    assert transport.resumed == []
    assert store.run.metadata["runtime_goal_contract"] == original
    assert store.run.metadata["xiaox_runtime"]["generation"] == 1
    assert result["failure_kind"] == ""
    assert "runtime_failure_kind" not in store.run.metadata
    assert [row["call_id"] for row in store.rows] == ["model-call", "missing-read"]
    assert [
        item.data["status"]
        for item in store.run.events
        if item.event_type == "runtime.goal.verified"
    ] == ["needs_work", "verified"]
