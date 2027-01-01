"""Native lifecycle facts must commit before host text and progress projections."""

from __future__ import annotations

import asyncio
import copy

import pytest

from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.infrastructure.xiaox import XiaoxTransportError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_posix_runtime import cli_protocol as cli_protocol
from tests.fixtures.xiaox_runtime import Store, Transport, completed, event
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


def _reply(setup_runtime, events, *, on_event=None, error=None, transport_type=Transport, timeout=None):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    transport = transport_type(store, events, error=error)
    reply = invoke(store, transport, completion_mode="reply", on_event=on_event)
    result = asyncio.run(reply if timeout is None else asyncio.wait_for(reply, timeout))
    return store, transport, result


def _events(store, *suffixes):
    kinds = {"runtime.xiaox." + suffix for suffix in suffixes}
    return [row for row in store.run.events if row.event_type in kinds]


def _assert_unsettled_reply(result):
    assert not result["ok"] and not result["reply_completed"]
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] is True and result["retryable"] is False


def _assert_missing_end(store, transport, result):
    _assert_unsettled_reply(result)
    assert result["execution_state"] == "unknown"
    assert store.run.status == "blocked"
    assert store.run.metadata["xiaox_runtime"]["coordinator_active"] is False
    assert len(transport.inputs) == 1
    assert not _events(store, "turn.completed")
    assert _events(store, "finished")[0].data["native_terminal_observed"] is False


def started_message(**fields):
    return event("item/started", {"item": {"id": "message-one", "type": "agentMessage", **fields}})


def _failed_turn(info, message=None):
    start, _, end = completed()
    error = {"codexErrorInfo": info}
    if message is not None:
        error["message"] = message
    end["payload"]["turn"].update(status="failed", error=error)
    return [start, end]


def test_repeated_lifecycle_events_publish_once_and_keep_terminal_item(setup_runtime):
    start, message, finish = completed("已核对的答复")
    late_start = started_message(text="")
    events = [start, copy.deepcopy(start), message, copy.deepcopy(message), late_start, finish]
    published = []
    store, _, result = _reply(setup_runtime, events, on_event=published.append)

    assert result["ok"] is True and result["output"] == "已核对的答复"
    assert [row["method"] for row in published] == [
        "turn/started",
        "item/completed",
        "turn/completed",
    ]
    native_events = _events(store, "turn.started", "item.completed", "turn.completed")
    assert len(native_events) == 3
    assert len(result["trajectory"]) == 3
    assert all(
        row["turn_id"] == "turn-one" and row["host_attempt"] == 1 for row in result["trajectory"]
    )
    assert "已核对的答复" not in repr(native_events)


def test_conflicting_item_completion_cannot_replace_original_candidate(setup_runtime):
    start, original, finish = completed("原始答复")
    conflicting = copy.deepcopy(original)
    conflicting["payload"]["item"]["text"] = "另一任务的伪造答复"
    published = []
    store, _, result = _reply(
        setup_runtime, [start, original, conflicting, finish], on_event=published.append
    )

    assert result["ok"] is False and result["reply_completed"] is False
    assert result["retryable"] is False
    assert result["reconciliation_required"] is True
    assert result["native_failure_code"] == "runtime_event_conflict"
    assert result["first_failure"] == {"kind": "runtime_event_conflict", "stage": "native_event"}
    assert "另一任务的伪造答复" not in result["output"]
    assert [row["method"] for row in published] == ["turn/started", "item/completed"]
    assert len(_events(store, "item.completed")) == 1
    assert "runtime_goal_verification" not in store.run.metadata


@pytest.mark.parametrize("identity", ["threadId", "turnId", "itemId"])
def test_inner_event_identity_cannot_override_the_authenticated_envelope(setup_runtime, identity):
    start, message, finish = completed("不能交付的跨身份答复")
    message["payload"][identity] = "foreign"
    store, _, result = _reply(setup_runtime, [start, message, finish])

    assert result["ok"] is False and result["reply_completed"] is False
    assert not _events(store, "item.completed")
    assert "不能交付的跨身份答复" not in result["output"]
    assert result["retryable"] is False


def test_identical_unsequenced_text_deltas_are_not_mistaken_for_duplicate_events(setup_runtime, mocker):
    polls = mocker.spy(Store, "observe_model_turn")
    start, message, finish = completed("哈哈")
    delta = event("item/agentMessage/delta", {"delta": "哈"}, item_id="message-one")
    private = [event("item/reasoning/" + kind, {"delta": "草稿"}) for kind in ("textDelta", "summaryTextDelta")]
    _, _, result = _reply(setup_runtime, [start, *private * 100, delta, copy.deepcopy(delta), message, finish])
    assert polls.call_count == 3

    assert result["ok"] is True and result["output"] == "哈哈"
    assert len(result["trajectory"]) == 3


@pytest.mark.parametrize("with_item_start", [False, True])
def test_completed_turn_cannot_publish_delta_without_item_completion(setup_runtime, with_item_start):
    start, _, finish = completed()
    events = [start]
    if with_item_start:
        events.append(started_message())
    events.extend(
        [event("item/agentMessage/delta", {"delta": "未经核验的正文"}, item_id="message-one"), finish]
    )
    store, transport, result = _reply(setup_runtime, events)

    _assert_unsettled_reply(result)
    assert not result["runtime_completed"]
    assert store.run.status == "blocked" and len(transport.started) == 1
    assert "未经核验的正文" not in result["output"]
    assert "未经核验的正文" not in store.run.final_output["xiaox_result"]["output"]
    assert _events(store, "turn.completed")
    assert not _events(store, "item.completed")
    exit_event = _events(store, "finished")[0]
    assert exit_event.data["native_terminal_observed"] is True
    assert exit_event.data["native_item_completion_missing"] is True


def test_missing_native_end_never_publishes_partial_message(setup_runtime, mocker):
    # An incomplete native dispatch must not be downgraded to a recoverable model-only wait.
    checkpoint = mocker.patch("app.infrastructure.xiaox.model_checkpoint.pending_model_checkpoint")
    delta = event("item/agentMessage/delta", {"delta": "未核验的部分答复"}, item_id="message-one")
    store, transport, result = _reply(setup_runtime, [completed()[0], started_message(), delta], timeout=5)
    _assert_missing_end(store, transport, result)
    checkpoint.assert_not_called()
    assert store.run.metadata["xiaox_runtime"]["revoked"] is True
    assert "exit" in store.log
    assert "未核验的部分答复" not in result["output"]
    metadata = store.run.metadata["xiaox_runtime"]
    turn = metadata["lifecycle"]["turns"]["turn-one"]
    assert turn["state"] == "interrupted" and turn["native_status"] == "inProgress"
    assert turn["items"]["message-one"]["state"] == "interrupted"
    assert turn["items"]["message-one"]["native_status"] == "inProgress"
    from app.infrastructure.xiaox.lifecycle import native_attempt_unsettled

    assert native_attempt_unsettled(metadata)
    assert _events(store, "attempt.interrupted")


def test_completed_turn_with_open_message_requires_original_readback(setup_runtime):
    start, _, finish = completed()
    message = started_message()
    _, _, result = _reply(setup_runtime, [start, message, finish])
    _assert_unsettled_reply(result)


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize(
    "failure,expected_code",
    [
        (ConnectionResetError("reset"), "xiaox_connection_lost"),
        (EOFError("closed pipe"), "xiaox_connection_lost"),
        (TimeoutError("read timeout"), "xiaox_timeout"),
        (
            XiaoxTransportError("xiaox_new_transport_error", "lost", outcome_unknown=True),
            "xiaox_new_transport_error",
        ),
    ],
)
def test_transport_interruption_has_durable_unknown_terminal(
    setup_runtime, started, failure, expected_code
):
    events = []
    if started:
        events = [
            completed()[0],
            started_message(),
            event("item/agentMessage/delta", {"delta": "未核验的断线草稿"}, item_id="message-one"),
        ]
    store, transport, result = _reply(setup_runtime, events, error=failure)

    _assert_missing_end(store, transport, result)
    assert result["native_failure_code"] == expected_code
    assert result["execution_state"] == result["exit_status"] == "unknown"
    assert not result["runtime_completed"]
    assert result["state_dimensions"]["execution_status"] == "unknown"
    assert store.run.final_output["xiaox_result"]["state_dimensions"]["execution_status"] == "unknown"
    assert "未核验的断线草稿" not in result["output"]
    assert store.run.metadata["non_retryable"] is True

    assert run_state_dimensions(store.run)["execution_status"] == "unknown"


def test_native_completion_contract_matches_pinned_codex_item_variants(cli_protocol):
    from xcagi_core import TURN_ENDS, observation_status

    assert set(cli_protocol["TurnStatus"]["enum"]) == {*TURN_ENDS, "inProgress"}
    variants = cli_protocol["ThreadItem"]["oneOf"]
    assert len(variants) == 19
    for variant in variants:
        fields = variant["properties"]
        kind, = fields["type"]["enum"]
        for started, expected in ((True, "inProgress"), (False, "completed")):
            assert observation_status(kind, started, None) == (
                None if "status" in fields else expected
            ), kind


def test_native_answers_match_pinned_codex_for_every_three_message_phase_order(cli_protocol):
    from itertools import product

    from xcagi_core import TurnMessages

    declared = [phase["enum"][0] for phase in cli_protocol["MessagePhase"]["oneOf"]]
    assert set(declared) == {"commentary", "partial_answer", "final_answer"}
    for phases in product([None, *declared], repeat=3):
        turn = TurnMessages()
        for i, phase in enumerate(phases):
            turn.complete(str(i), f"答复{i}", phase, True)
        # Last explicit final wins. Only unphased text may serve as a legacy answer.
        eligible = "final_answer" if "final_answer" in phases else None
        expected = next((f"答复{i}" for i in (2, 1, 0) if phases[i] == eligible), "")
        assert turn.response() == expected, phases


@pytest.mark.parametrize("phase", ["partial_answer", "commentary", None, "final_answer"])
def test_turn_preserves_explicit_final_over_late_nonfinal(setup_runtime, phase):
    start, message, finish = completed("已确认")
    message["payload"]["item"]["phase"] = "final_answer"
    later = {"id": "later", "type": "agentMessage", "text": "后到", "phase": phase}
    events = [start, message, event("item/completed", {"item": later}), finish]
    _, transport, result = _reply(setup_runtime, events)
    assert result["ok"] and len(transport.inputs) == 1
    assert result["output"] == ("后到" if phase == "final_answer" else "已确认")


@pytest.mark.parametrize("phase", ["final_answer", "commentary"])
def test_late_delta_cannot_change_completed_message_or_block_final_answer(setup_runtime, phase):
    start, message, finish = completed("原始完整答复")
    message["payload"]["item"]["phase"] = phase
    late_delta = event(
        "item/agentMessage/delta", {"delta": "迟到且未经核验的内容"}, item_id="message-one"
    )
    notices = [start, message, late_delta, copy.deepcopy(message)]
    if phase == "commentary":
        notices.append(
            event(
                "item/completed",
                {"item": {"id": "final", "type": "agentMessage", "text": "原始完整答复"}},
            )
        )
    notices.append(finish)
    store, _, result = _reply(setup_runtime, notices)
    assert result["ok"] and result["output"] == "原始完整答复"
    assert "迟到且未经核验" not in repr(store.run.final_output)
    completions = _events(store, "item.completed")
    assert len(completions) == (2 if phase == "commentary" else 1)
    assert completions[0].data["item_id"] == "message-one"


@pytest.mark.parametrize("readback", ["success", "eof", "disconnect"])
def test_native_terminal_commits_before_optional_message_readback(setup_runtime, readback):
    start, message, finish = completed("原始快照的答复")
    opened = started_message(text="")
    finish["terminal_readback_pending"] = True
    message["observation_source"] = "native_snapshot"

    class ReadbackTransport(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            async for row in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield row
            turn = self.store.run.metadata["xiaox_runtime"]["lifecycle"]["turns"]["turn-one"]
            assert turn["state"] == "completed"
            assert turn["items"]["message-one"]["state"] == "running"
            if readback == "success":
                yield message
            elif readback == "disconnect":
                raise ConnectionResetError("readback disconnected after terminal")

    published = []
    store, transport, result = _reply(
        setup_runtime,
        [start, opened, finish],
        transport_type=ReadbackTransport,
        on_event=published.append,
    )
    assert len(transport.inputs) == 1
    terminal_events = _events(store, "turn.completed")
    assert len(terminal_events) == 1
    assert terminal_events[0].data["next_status"] == "completed"
    assert [row["method"] for row in published][:3] == [
        "turn/started", "item/started", "turn/completed",
    ]
    if readback == "success":
        assert result["ok"] and result["reply_completed"]
        assert result["output"] == "原始快照的答复"
        assert published[-1]["method"] == "item/completed"
    else:
        _assert_unsettled_reply(result)
        assert store.run.status == "blocked"
        assert not _events(store, "item.completed")
    exit_event = _events(store, "finished")[0]
    assert exit_event.data["native_terminal_observed"] is True


@pytest.mark.parametrize("identity", [None, 7, ["invalid"]])
def test_readback_requires_valid_item_identity(setup_runtime, identity, caplog):
    start, message, finish = completed("不得发布")
    finish["terminal_readback_pending"] = True
    message["observation_source"] = "native_snapshot"
    message["item_id"] = message["payload"]["item"]["id"] = identity
    store, _, result = _reply(setup_runtime, [start, started_message(), finish, message])
    _assert_unsettled_reply(result)
    assert "终态后仅允许原生已观察条目回读" in caplog.text
    assert not _events(store, "item.completed")


def test_feedback_projection_uses_committed_item_status_and_event_identity(setup_runtime):
    start, message, finish = completed("原任务已核对")
    # Extra turn metadata must not override the actual completed item.
    message["payload"]["turn"] = {"id": "turn-one", "status": "inProgress"}
    published = []
    store, _, result = _reply(
        setup_runtime, [start, message, copy.deepcopy(message), finish], on_event=published.append
    )

    assert result["reply_completed"] and result["output"] == "原任务已核对"
    assert len(published) == len(result["trajectory"]) == 3
    originals = {row.event_id: row for row in store.run.events}
    for projection, trajectory in zip(published, result["trajectory"], strict=True):
        original = originals[projection["event_id"]]
        assert projection["event_id"] == trajectory["event_id"]
        assert projection["run_id"] == original.run_id
        assert projection["task_id"] == original.data["task_id"]
        assert projection["lifecycle_sequence"] == original.data["sequence"]
        assert trajectory["status"] == original.data["status"]
    assert published[1]["payload"]["item"]["status"] == "completed"
    assert "原任务已核对" not in repr(published)


@pytest.mark.parametrize(
    ("info", "code", "message"),
    [
        ("contextWindowExceeded", "xiaox_context_limit", "上下文"),
        ("rateLimitExceeded", "xiaox_rate_limit", "限流"),
        ("serverOverloaded", "xiaox_overloaded", "过载"),
        ({"responseStreamDisconnected": {"httpStatusCode": 502}}, "xiaox_stream_lost", "断开"),
        ({"httpConnectionFailed": {"httpStatusCode": 403}}, "xiaox_connection_failed", "连接"),
    ],
)
def test_native_error_category_reaches_chat_without_raw_error_or_replay(
    setup_runtime, info, code, message
):
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.agent_runtime.public_result import public_runtime_result

    store, transport, result = _reply(setup_runtime, _failed_turn(info, "private-provider-detail"))
    assert not result["ok"] and result["execution_state"] == "failed"
    assert result["failure_kind"] == store.run.metadata["runtime_failure_kind"] == code
    assert message in runtime_chat_payload(public_runtime_result(result))["data"]["text"]
    assert "private-provider-detail" not in repr((result, store.run.events))
    assert len(transport.inputs) == 1


def test_native_capability_rejection_uses_existing_blocked_task_contract(setup_runtime):
    from app.application.agent_orchestrator.task_execution_models import xiaox_queue_outcome

    events = _failed_turn(
        {"httpConnectionFailed": {"httpStatusCode": 422}},
        'unexpected status 422: {"detail":{"code":"model_capability_unverified",'
        '"required":["schema","tools"],"message":"private-model-detail"}}',
    )
    store, _, result = _reply(setup_runtime, events)
    assert result["execution_state"] == "blocked", result
    assert result["error_code"] == "runtime_qualification_required"
    assert result["failure_stage"] == "runtime_setup"
    assert result["retryable"] is False and result["resume_required"] is False, {
        key: result.get(key)
        for key in (
            "retryable",
            "resume_required",
            "verification_state",
            "terminal_code",
            "reconciliation_required",
            "execution_started",
        )
    }
    assert xiaox_queue_outcome(result) == ("blocked", "runtime_qualification_required")
    assert result["state_dimensions"]["execution_status"] == "blocked"
    assert not store.run.metadata.get("model_requests")
    assert "private-model-detail" not in repr(result)


def _failure_with_unsettled_usage(setup_runtime, events, **pending):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")

    def record(_event):
        store.run.metadata["xiaox_runtime"].update(copy.deepcopy(pending))

    result = asyncio.run(
        invoke(store, Transport(store, events), completion_mode="reply", on_event=record)
    )
    assert result["reconciliation_required"] is True
    assert result["retryable"] is False
    return result


def test_capability_rejection_cannot_hide_prior_unsettled_model_receipt(setup_runtime):
    events = _failed_turn(
        {"httpConnectionFailed": {"httpStatusCode": 422}},
        '{"detail":{"code":"model_capability_unverified","required":["tools"]}}',
    )
    result = _failure_with_unsettled_usage(
        setup_runtime, events, model_requests={"original-request": {"state": "unknown"}}
    )
    assert result.get("error_code") != "runtime_qualification_required"


def test_native_error_does_not_override_unsettled_usage(setup_runtime):
    result = _failure_with_unsettled_usage(
        setup_runtime, _failed_turn("rateLimitExceeded"), model_reconciliation_required=True
    )
    assert result["failure_kind"] == "model_usage_unknown"


def test_readback_and_publication_require_the_same_authenticated_attempt():
    from xcagi_core import AgentTurn

    from app.infrastructure.xiaox.binding import XiaoxBindingError

    turn = AgentTurn("thread")
    event = {"thread_id": "thread", "turn_id": "turn", "method": "turn/started"}
    turn.observe(event, dict, XiaoxBindingError)
    turn.commit(dict(event, method="turn/completed", terminal_readback_pending=True), {"status": "completed"})
    item = {"id": "m", "type": "agentMessage", "text": "verified"}
    snapshot = dict(event, method="item/completed", observation_source="native_snapshot", payload={"item": item})
    row = {"type": "agentMessage", "native_status": "inProgress"}
    ledger = {"thread_id": "thread", "generation": 1, "host_attempt": 1, "native_status": "completed", "items": {"m": row}}
    attempt = {"turn_id": "turn", "generation": 1, "host_attempt": 1}
    valid = {"runtime_attempt": attempt, "lifecycle": {"turns": {"turn": ledger}}}
    for key, value in (("generation", 2), ("host_attempt", 2), ("turn_id", "old"), ("host_attempt", None)):
        stale = dict(valid, runtime_attempt={**attempt, key: value})
        with pytest.raises(XiaoxBindingError, match="回读"):
            turn.observe(snapshot, stale.copy, XiaoxBindingError)
        assert turn.response(stale) is None
    ledger["thread_id"] = "other"
    with pytest.raises(XiaoxBindingError, match="回读"):
        turn.observe(snapshot, valid.copy, XiaoxBindingError)
    ledger["thread_id"] = "thread"
    item["status"] = None
    with pytest.raises(XiaoxBindingError, match="回读"):
        turn.observe(snapshot, valid.copy, XiaoxBindingError)
    del item["status"]
    turn.observe(snapshot, valid.copy, XiaoxBindingError)
    turn.commit(snapshot, {"item_type": "agentMessage", "item_id": "m", "status": "completed"})
    assert turn.response(valid) is None
    row["native_status"] = "completed"
    assert turn.response(stale) is None
    assert turn.response(valid) == "verified"
