import asyncio
import json
from uuid import uuid4

import pytest

from app.application import (
    support_employee_origin as origin,
    user_cs_im_bridge as bridge,
)
from app.fastapi_routes import desktop_automation as routes
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.fixture
def receive(runtime_entry, tmp_path, monkeypatch):
    from app.application import desktop_consent
    from app.utils import deployment

    state = runtime_entry
    request = state.actor.request
    request.scope["client"] = ("127.0.0.1", 41234)
    context = {**state.actor.context, "_local_admin_request": True}
    scope = {
        "owner": str(context["user_id"]),
        "tenant": str(context["tenant_id"]),
        "authorization_sha256": origin._canonical(context["_actor_authorization"]),
    }
    monkeypatch.setattr(
        origin,
        "_authorized_request",
        lambda req, ctx: scope if ctx == context else None,
    )
    monkeypatch.setattr(origin, "_scope", lambda ctx: scope if ctx == context else None)
    monkeypatch.setattr(routes, "request_runtime_context", lambda _: context)
    monkeypatch.setattr(deployment, "is_desktop_mode", lambda: True)
    monkeypatch.setattr(
        desktop_consent, "reception_level", lambda _: asyncio.sleep(0, result=5)
    )
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bridge, "is_explicit_wechat_contact", lambda _: True)
    monkeypatch.setattr(bridge, "match_wechat_target", lambda *a: True)
    event = str(uuid4())
    body = {
        "contact": "synthetic-contact",
        "message": "synthetic-private-text",
        "event": event,
    }

    def send(mode="needs_help", new_event=False, group=False, message=None, **decision):
        if new_event:
            body["event"] = str(uuid4())
            body["message"] = "synthetic-private-text-" + body["event"]
            body["contact"] = "synthetic-" + body["event"]
        body["is_group"] = group
        if message is not None:
            body["message"] = message

        async def llm(*args):
            if mode == "empty":
                return ""
            if mode == "skip":
                return json.dumps({"should_reply": False})
            if mode == "timeout":
                raise TimeoutError()
            if mode == "unknown":
                raise RuntimeError("side effect uncertain")
            return json.dumps(
                {
                    "reply_mode": mode,
                    "intent": "support",
                    "need": "delivery",
                    "should_reply": True,
                    "handoff": True,
                    "reply": "untrusted",
                    **decision,
                }
            )

        monkeypatch.setattr(bridge, "_wechat_llm_caller", lambda _: llm)
        return asyncio.run(routes.wechat_reception(body, request))

    return state, send, context


@pytest.mark.parametrize(
    "decision,topic,message",
    [
        ({"need": "order", "should_reply": False}, "order", None),
        ({"need": "none", "business_question": "order"}, "order", None),
        ({"need": "technical", "intent": "other", "handoff": False}, "technical", None),
        ({"need": "ticket", "intent": "consult"}, "ticket", None),
        ({"intent": "ticket", "need": "account", "public_topic": "account_login"}, "account", "合成订货单ZXF-723已扣费，权益页面没变化"),
        ({"intent": "support", "need": "delivery", "public_topic": "installation_error"}, "delivery", "虚构订制件PK-903交付验收失败；安装包版本错"),
        ({"intent": "support", "need": "technical", "public_topic": "general"}, "technical", "合成故障号CR-782，导出导致宿主退出，日志由客户保留"),
    ],
)
def test_private_review_due_before_dispatch(receive, monkeypatch, tmp_path, decision, topic, message):
    state, send, context = receive
    with monkeypatch.context() as patch:
        patch.setattr(origin, "take_over_support", lambda *_: asyncio.sleep(0, result="unavailable"))
        result = send("needs_help" if message else "public_guide", message=message, summary=message or "synthetic-note", **decision)
    (source,) = state.repository.list_recent()
    assert source.metadata.get("support_topic") == topic
    case = state.repository.get_task(
        user_id=source.user_id, task_id=source.metadata["task_context"]["task_id"]
    ).metadata["support_case"]
    assert case == {
        "origin": source.run_id,
        "reason": "customer_scope_required",
        "accepted": False,
        "state": "review_due",
    }
    assert result["action"] == "skip" and "reply" not in result
    assert "synthetic-" not in repr(source)
    assert result["support_help_reason"] == topic
    if message:
        assert message not in repr(source)
        assert not any(message in p.read_text() for p in tmp_path.glob("user-cs-im/*/state.json"))
    assert state.repository.get_task(
        user_id=source.user_id, task_id=source.metadata["task_context"]["task_id"], tenant_id="foreign"
    ) is None
    foreign = dict(context, tenant_id="foreign")
    assert asyncio.run(origin.take_over_support(foreign, source.run_id)) == "unavailable"
    assert send()["action"] == "skip"
    assert len(state.repository.list_recent()) == 1
    origin._review_cursor.clear()
    asyncio.run(origin.recover_support_reviews(state.actor.request, context))
    task = state.repository.get_task(user_id=source.user_id, task_id=source.metadata["task_context"]["task_id"])
    child = state.repository.get(task.active_run_id)
    assert task.attempt == 2 and child.metadata["runtime_allowed_actions"] == []
    assert child.metadata["_xiaox_input_data"]["topic"] == topic
    assert child.metadata["_xiaox_input_data"]["customer_binding"] == "unverified"
    if message:
        assert message not in repr(child)
    state.drain(child.run_id)
    assert not state.repository.get_task(user_id=source.user_id, task_id=task.task_id).metadata["support_case"]["accepted"]


def test_same_task(receive):
    state, send, context = receive
    result = send()
    assert result["support_help_state"] == "customer_scope_required", result
    rows = state.repository.list_recent()
    assert len(rows) == 2, [(r.intent, r.status) for r in rows]
    child = next(r for r in rows if r.intent == "xiaox.runtime")
    source = next(r for r in rows if r.intent == origin.INTENT)
    task = source.metadata["task_context"]["task_id"]
    assert child.metadata["task_context"]["task_id"] == task
    assert child.metadata["runtime_allowed_actions"] == []
    assert result["action"] == "skip" and "reply" not in result
    assert child.metadata["_xiaox_input_data"] == {
        "support_origin_id": source.run_id,
        "reason": "customer_scope_required",
        "customer_binding": "unverified",
        "topic": "delivery",
    }
    assert child.status == "queued"
    assert (
        state.repository.get_task(user_id=source.user_id, task_id=task).active_run_id
        == child.run_id
    )
    assert "synthetic-private-text" not in repr(
        rows
    ) and "synthetic-contact" not in repr(rows)
    assert send()["action"] == "skip"
    assert len(state.repository.list_recent()) == 2
    state.drain(child.run_id)
    assert len(state.calls) == 1
    case = state.repository.get_task(user_id=source.user_id, task_id=task).metadata[
        "support_case"
    ]
    # External-runtime double completes a turn, not a verifiable business receipt.
    assert state.repository.get(child.run_id).status == "completed"
    assert state.repository.get_task(user_id=source.user_id, task_id=task).metadata[
        "reconciliation_required"
    ]
    assert case["state"] == "reconcile" and not case["accepted"]
    assert asyncio.run(origin.take_over_support(context, source.run_id)) == "reconcile"
    assert state.queue.claim("second-worker", lease_seconds=120) is None


@pytest.mark.parametrize("mode", ["wait_customer", "refused", "timeout"])
def test_no_outbound_retry(receive, mode):
    state, send, context = receive
    reply = send(mode)
    rows = state.repository.list_recent()
    if mode == "timeout":
        assert reply["action"] == "skip" and reply["support_review"] == "queued"
        assert len(rows) == 2
    else:
        assert len(rows) == 1
        assert rows[0].metadata["support_review"] == mode
        assert asyncio.run(origin.take_over_support(context, rows[0].run_id)) == "held"


@pytest.mark.parametrize("controlled", ["", "human", "accepted", "archived", "cancel"])
def test_reopen_after_crash(receive, monkeypatch, controlled):
    from app.application import wechat_reception
    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )

    state, send, context = receive
    with monkeypatch.context() as patch:
        patch.setattr(
            origin,
            "take_over_support",
            lambda *_: asyncio.sleep(0, result="unavailable"),
        )
        send()
    repo = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    monkeypatch.setattr(origin, "_repo", lambda: repo)
    (source,) = repo.list_recent()
    if controlled in ("human", "accepted"):
        from app.db.models.agent import AgentTaskRecord

        with state.actor.factory.begin() as db:
            task = db.query(AgentTaskRecord).one()
            metadata = json.loads(task.metadata_json)
            metadata["support_case"].update(
                state=controlled, accepted=controlled == "accepted"
            )
            task.metadata_json = json.dumps(metadata)
    if controlled == "archived":
        repo.archive_task(
            user_id=source.user_id,
            task_id=source.metadata["task_context"]["task_id"],
            archived_at=source.updated_at,
        )
    if controlled == "cancel":
        repo.request_task_control(source.run_id, "cancel", requested_by=source.user_id)
    monkeypatch.setattr(
        wechat_reception, "campus_outbox_claim", lambda _: asyncio.sleep(0, result={})
    )
    for _ in range(2):
        asyncio.run(routes.wechat_outbox_claim(state.actor.request))
    assert len(repo.list_recent()) == (1 if controlled else 2)


def test_unknown_no_replay(receive):
    state, send, context = receive
    assert send("unknown")["action"] == "skip"
    (source,) = state.repository.list_recent()
    assert source.status == "failed"
    assert asyncio.run(origin.take_over_support(context, source.run_id)) == "held"
    assert send()["action"] == "skip"
    assert state.queue.claim("worker", lease_seconds=120) is None


@pytest.mark.parametrize(
    "mode,group,expected",
    [("empty", False, 2), ("empty", True, 1), ("skip", False, 1), ("skip", True, 1)],
)
def test_silence(receive, mode, group, expected):
    state, send, context = receive
    assert send(mode, group=group)["action"] == "skip"
    rows = state.repository.list_recent()
    assert len(rows) == expected
    if expected == 2:
        source = next(r for r in rows if r.intent == origin.INTENT)
        task = state.repository.get_task(
            user_id=source.user_id, task_id=source.metadata["task_context"]["task_id"]
        )
        assert (
            task.metadata["support_case_next_action"]["action"]
            == "bind_verified_customer_ticket"
        )
        assert (
            task.metadata["support_case_next_action"]["blocked_on"]
            == "customer_binding_unverified"
        )


def test_fair_scan(receive, monkeypatch):
    state, send, context = receive
    with monkeypatch.context() as patch:
        patch.setattr(
            origin,
            "take_over_support",
            lambda *_: asyncio.sleep(0, result="unavailable"),
        )
        for _ in range(5):
            send(new_event=True)
    from app.db.models.agent import AgentTaskRecord

    with state.actor.factory.begin() as db:
        ids = [
            row.active_run_id
            for row in db.query(AgentTaskRecord).order_by(AgentTaskRecord.id).all()
        ]
    assert len(ids) == 5
    original = origin.take_over_support

    async def blocked(ctx, run_id):
        if run_id in ids[:4]:
            if run_id == ids[0]:
                raise RuntimeError("first row failed")
            return "held"
        return await original(ctx, run_id)

    monkeypatch.setattr(origin, "take_over_support", blocked)
    origin._review_cursor.clear()
    for _ in range(2):
        asyncio.run(origin.recover_support_reviews(state.actor.request, context))
    assert len(state.repository.list_recent()) == 6
    assert (
        state.repository.get_task(
            user_id=str(state.actor.user_id),
            task_id=state.repository.get(ids[-1]).metadata["task_context"]["task_id"],
        ).attempt
        == 2
    )
