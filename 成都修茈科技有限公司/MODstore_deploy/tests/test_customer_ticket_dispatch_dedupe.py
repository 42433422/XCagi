"""Customer intake accepts real reports without duplicate durable dispatch."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from modstore_server import customer_service_api
from modstore_server.customer_issue_intake import INTAKE_EVENT
from modstore_server.customer_service_tools import json_loads
from modstore_server.customer_ticket_intake_review import IntakeReview
from modstore_server.eventing.db_outbox import OutboxEvent
from modstore_server.models import get_session_factory
from modstore_server.models_cs import CustomerServiceTicket
from tests.test_customer_service_api import _as_user, _make_user

BASE = "/api/customer-service"
REPORT = "库存页面点击保存后报错 QA-X1，重启仍可复现，请帮忙提交客服工单。"


def _post(client, message=REPORT, **kwargs):
    res = client.post(f"{BASE}/chat", json={"message": message, **kwargs})
    assert res.status_code == 200, res.text
    return res.json()


def _events(ticket):
    with get_session_factory()() as db:
        return (
            db.query(OutboxEvent)
            .filter(OutboxEvent.event_name == INTAKE_EVENT)
            .filter(OutboxEvent.aggregate_id.startswith(ticket["ticket_no"] + ":"))
            .count()
        )


def _review_fixture(monkeypatch):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    scheduled = []
    monkeypatch.setattr(customer_service_api, "_schedule_customer_ticket_incident", scheduled.append)

    async def review(report):
        if "明确虚构" in report:
            return IntakeReview(
                disposition="invalid", reason="合成虚构", evidence_excerpt="明确虚构"
            )
        if "无关第三方" in report:
            return IntakeReview(
                disposition="out_of_scope", reason="合成不属范围", evidence_excerpt="无关第三方"
            )
        if "QA-X1" in report:
            return IntakeReview(
                disposition="actionable", intent="product_issue",
                reason="合成有效报告", evidence_excerpt="点击保存后报错 QA-X1",
            )
        return IntakeReview(disposition="needs_review", reason="合成待核实")

    monkeypatch.setattr(customer_service_api, "review_report_async", review)
    return scheduled


def test_empty_filing_and_negative_review_never_dispatch(client, monkeypatch):
    scheduled = _review_fixture(monkeypatch)
    user = _make_user("qa_empty")
    with _as_user(user):
        for request in ("提交工单", "帮我建个工单。", "麻烦帮我创建一个售后工单"):
            body = _post(client, request)
            assert body["ticket"] is None
            assert "尚未建单" in body["message"]["content"]
        for request in (
            "明确虚构的页面故障，并未发生，请提交工单。",
            "无关第三方的设备打不开，请提交工单。",
            "暂不清楚问题，请提交工单。",
        ):
            row = _post(client, request)["ticket"]
            assert row["dispatch_status"] == "pending_review"
            assert _events(row) == 0
    assert scheduled == []


def test_same_event_once_even_concurrent_retries(client, monkeypatch):
    scheduled = _review_fixture(monkeypatch)
    user = _make_user("qa_repeat")
    with _as_user(user):
        initial = _post(client)
        ticket = initial["ticket"]
        sid = initial["session"]["id"]
        assert _events(ticket) == 1
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(_post, client, session_id=sid) for _ in range(2)]
            repeats = [future.result() for future in futures]
        assert all(value["ticket"]["id"] == ticket["id"] for value in repeats)
        assert _events(ticket) == 1
    assert scheduled == [{"ticket_id": ticket["id"]}]
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket["id"])
        assert not row.closed_at
        assert not json_loads(row.evidence_json, {}).get("resolution", {}).get("repair_verified")


def test_cross_session_same_owner_prompt_distinct_scope_and_new_incident(client, monkeypatch):
    _review_fixture(monkeypatch)
    owner, other = _make_user("qa_owner"), _make_user("qa_other")
    scope = {"order_no":"QA-ORDER-A", "evidence":{"device":"A","occurred_at":"08:00"}}
    with _as_user(owner):
        initial = _post(client, context=scope)
        old = initial["ticket"]
        original_session = initial["session"]["id"]
        duplicate = _post(client, context=scope)
        assert duplicate["ticket"] is None
        assert old["ticket_no"] in duplicate["message"]["content"]
        new_material = _post(
            client, context={"order_no":"QA-ORDER-D", "evidence":{"device":"D","occurred_at":"10:00"}},
            session_id=original_session,
        )
        assert new_material["ticket"] is None
        assert "附加材料不同" in new_material["message"]["content"]
        assert old["ticket_no"] in new_material["message"]["content"]
        assert _events(old) == 1
        with get_session_factory()() as db:
            unchanged = db.get(CustomerServiceTicket, old["id"])
            assert json_loads(unchanged.evidence_json, {}).get("order_no") == "QA-ORDER-A"

        for changed in (
            {"order_no":"QA-ORDER-B", "evidence":scope["evidence"]},
            {"order_no":"QA-ORDER-A", "evidence":{"device":"B","occurred_at":"08:00"}},
            {"order_no":"QA-ORDER-A", "evidence":{"device":"A","occurred_at":"09:00"}},
        ):
            new = _post(client, context=changed)["ticket"]
            assert new and new["id"] != old["id"]
        explicit_new = _post(
            client, REPORT + " 这是另一次独立故障，发生时间为09:20，请另建工单。",
            context=scope, session_id=original_session,
        )["ticket"]
        assert explicit_new and explicit_new["id"] != old["id"]
    with _as_user(other):
        assert client.get(f"{BASE}/tickets/{old['id']}").status_code in (403,404)
        own = _post(client, context=scope)["ticket"]
        assert own and own["id"] != old["id"] and own["user_id"] == other.id
    # Fixture establishes a previous independently closed event; a fresh report
    # must not be suppressed by an old resolved record.
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, old["id"])
        row.status = "resolved"
        row.closed_at = datetime.now(UTC)
        db.commit()
    with _as_user(owner):
        new = _post(client, context=scope)["ticket"]
        assert new and new["id"] != old["id"]

def test_pre_upgrade_chat_event_does_not_dispatch_again(client, monkeypatch):
    scheduled = _review_fixture(monkeypatch)
    owner = _make_user("qa_legacy")
    with _as_user(owner):
        original = _post(client)
        ticket = original["ticket"]
        assert _events(ticket) == 1
        # Historical chat events used a digest of mutable evidence and thus a
        # different key than the current request fingerprint.
        with get_session_factory()() as db:
            event = db.query(OutboxEvent).filter(
                OutboxEvent.event_name == INTAKE_EVENT,
                OutboxEvent.aggregate_id.startswith(ticket["ticket_no"] + ":"),
            ).one()
            event.aggregate_id = ticket["ticket_no"] + ":old-legacy-fingerprint"
            event.idempotency_key = INTAKE_EVENT + ":" + event.aggregate_id
            event.event_id = "legacy-fixture-" + ticket["ticket_no"]
            db.commit()
        repeated = _post(client, session_id=original["session"]["id"])
        assert repeated["ticket"]["id"] == ticket["id"]
        assert _events(ticket) == 1
    assert scheduled == [{"ticket_id": ticket["id"]}]
