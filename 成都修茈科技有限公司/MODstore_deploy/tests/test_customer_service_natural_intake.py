"""Natural ticket submissions retain the existing owner and review gate."""

from __future__ import annotations

import pytest

from modstore_server import customer_service_api
from modstore_server.customer_service_tools import json_loads
from modstore_server.customer_ticket_intake_review import IntakeReview
from modstore_server.models import get_session_factory
from modstore_server.models_cs import CustomerServiceTicket
from tests.test_customer_service_api import _as_user, _make_user
from tests.test_customer_service_public_manual import ORIGINAL_INSTALL_CONSULTATION

BASE = "/api/customer-service"


def test_install_consultation_is_model_independent_and_creates_no_ticket(client, monkeypatch):
    async def no_model(*args, **kwargs):
        raise AssertionError("ordinary public installation help must not need ticket review")

    monkeypatch.setattr(customer_service_api, "review_report_async", no_model)
    monkeypatch.setattr(
        customer_service_api,
        "_schedule_customer_ticket_incident",
        lambda *_: pytest.fail("consultation dispatched a ticket"),
    )
    owner = _make_user("public_setup")
    session_id = None
    with _as_user(owner):
        for message in (
            "请问怎么安装？",
            "登录步骤",
            "软件安装好后，我该怎么用购买时的企业账号登录？",
            "假设五星花定制会计员工已经授权，怎么在企业版安装并启用？",
            "只咨询不创建工单：怎么下载、安装、登录，定制会计AI员工怎么授权，如果遇到报错怎么办？",
            ORIGINAL_INSTALL_CONSULTATION,
        ):
            res = client.post(f"{BASE}/chat", json={"message": message, "session_id": session_id})
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["ticket"] is None
            assert "/download" in body["message"]["content"]
            assert "企业账号登录" in body["message"]["content"]
            assert "错误原文" in body["message"]["content"]
            assert "/market/customer-service" in body["message"]["content"]
            assert "不表示已经查到、交付或授权任何员工" in body["message"]["content"]
            assert body["intent"]["need_ticket"] is False
            session_id = body["session"]["id"]
    with get_session_factory()() as db:
        assert db.query(CustomerServiceTicket).filter_by(user_id=owner.id).count() == 0


def test_public_site_installation_consultation_needs_no_model(client, monkeypatch):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: pytest.fail("setup needs no model")
    )
    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    for page_id in ("solutions", "home"):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": page_id,
                "messages": [{"role": "user", "content": ORIGINAL_INSTALL_CONSULTATION}],
            },
        )
        assert response.status_code == 200, response.text
        assert "/download" in response.json()["content"]
        assert "企业账号登录" in response.json()["content"]


def test_mixed_installation_and_real_ticket_request_preserves_intake(client, monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        customer_service_api, "_schedule_customer_ticket_incident", scheduled.append
    )

    async def review(text):
        return IntakeReview(
            disposition="needs_review",
            intent="product_issue",
            reason="合成待核实",
            evidence_excerpt=text,
        )

    monkeypatch.setattr(customer_service_api, "review_report_async", review)
    owner = _make_user("mixed_setup")
    with _as_user(owner):
        message = "只咨询如何下载，另请开个售后工单"
        response = client.post(f"{BASE}/chat", json={"message": message})
        assert response.status_code == 200, response.text
        ticket = response.json()["ticket"]
        assert ticket and ticket["user_id"] == owner.id
        assert ticket["summary"] == message
        assert ticket["dispatch_status"] == "pending_review"
    assert scheduled == []


def test_already_encountered_fault_is_not_a_hypothetical_install_question(client, monkeypatch):
    reviewed = []

    async def review(text):
        reviewed.append(text)
        return IntakeReview(
            disposition="needs_review",
            intent="product_issue",
            reason="合成待核实",
            evidence_excerpt=text,
        )

    monkeypatch.setattr(customer_service_api, "review_report_async", review)
    owner = _make_user("reported_install_fault")
    questions = [
        "只咨询安装，我已经遇到安装报错怎么办？",
        "只咨询安装，我已经遇到登录报错怎么办？",
    ]
    with _as_user(owner):
        for question in questions:
            response = client.post(f"{BASE}/chat", json={"message": question})
            assert response.status_code == 200, response.text
            assert response.json()["ticket"] is None
    assert reviewed == questions


def test_natural_affirmative_intake_stays_owned_and_deduplicated(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    scheduled = []
    monkeypatch.setattr(
        customer_service_api, "_schedule_customer_ticket_incident", scheduled.append
    )

    async def review_unavailable(text):
        return IntakeReview(
            disposition="needs_review",
            intent="product_issue",
            reason="合成审查服务不可用",
            evidence_excerpt=text,
        )

    monkeypatch.setattr(customer_service_api, "review_report_async", review_unavailable)
    owner, other = _make_user("natural_owner"), _make_user("natural_other")
    report = (
        "库存页面 TEST-E02 打不开，重启仍失败。请帮忙提交客服工单，只登记，不启动真实故障修复。"
    )
    with _as_user(owner):
        for phrase in (
            "库存页面 TEST-E02 打不开，暂时不要提交客服工单。",
            "请问如何提交客服工单？",
            "库存页面 TEST-E02 打不开，不需要提交工单。",
            "只咨询安装后卡住了，不创建工单。",
            "我只是问价格，请不要创建工单。",
        ):
            res = client.post(f"{BASE}/chat", json={"message": phrase, "context": {}})
            assert res.status_code == 200, res.text
            assert res.json()["ticket"] is None
        res = client.post(f"{BASE}/chat", json={"message": report, "context": {}})
        assert res.status_code == 200, res.text
        ticket = res.json()["ticket"]
        assert ticket is not None
        assert ticket["user_id"] == owner.id and ticket["summary"] == report
        assert ticket["dispatch_status"] == "pending_review" and scheduled == []
        repeat = client.post(
            f"{BASE}/chat",
            json={
                "message": report,
                "context": {},
                "session_id": res.json()["session"]["id"],
            },
        )
        assert repeat.status_code == 200, repeat.text
    with get_session_factory()() as db:
        rows = db.query(CustomerServiceTicket).filter_by(user_id=owner.id).all()
        assert len(rows) == 1
        assert rows[0].status == "open"
        assert (
            json_loads(rows[0].evidence_json, {})["intake_review"]["disposition"] == "needs_review"
        )
    with _as_user(other):
        assert client.get(f"{BASE}/tickets/{ticket['id']}").status_code in (403, 404)
    assert scheduled == []


def test_natural_intake_actionable_review_uses_existing_dispatch(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    scheduled = []
    monkeypatch.setattr(
        customer_service_api, "_schedule_customer_ticket_incident", scheduled.append
    )
    report = "库存页面 TEST-E03 按保存后提示失败，重启后可复现。请帮忙提交客服工单。"

    async def reviewed(text):
        assert text == report
        return IntakeReview(
            disposition="actionable",
            intent="product_issue",
            reason="合成审查：现象具体，明确请求受理",
            evidence_excerpt="按保存后提示失败，重启后可复现",
        )

    monkeypatch.setattr(customer_service_api, "review_report_async", reviewed)
    owner = _make_user("natural_actionable")
    with _as_user(owner):
        res = client.post(f"{BASE}/chat", json={"message": report, "context": {}})
        assert res.status_code == 200, res.text
    ticket = res.json()["ticket"]
    assert ticket is not None and ticket["user_id"] == owner.id and ticket["summary"] == report
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket["id"])
        assert row is not None
        assert json_loads(row.evidence_json, {})["intake_review"]["disposition"] == "actionable"
    assert scheduled == [{"ticket_id": ticket["id"]}]


def test_server_offer_natural_consent_uses_original_pending_review(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from modstore_server.models_cs import CustomerServiceMessage

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    scheduled = []
    monkeypatch.setattr(
        customer_service_api, "_schedule_customer_ticket_incident", scheduled.append
    )

    async def review(text):
        if "第三方" in text:
            return IntakeReview(
                disposition="out_of_scope",
                intent="general",
                reason="第三方无关",
                evidence_excerpt=text,
            )
        if "无法确定" in text:
            return IntakeReview(
                disposition="needs_review",
                intent="product_issue",
                reason="无法确定",
                evidence_excerpt=text,
            )
        return IntakeReview(
            disposition="actionable",
            intent="product_issue",
            reason="合成审查",
            evidence_excerpt=text,
        )

    monkeypatch.setattr(customer_service_api, "review_report_async", review)
    report = "库存页面点击保存后报错 TEST-E06，重启仍可复现，请帮我处理。"
    owner, other = _make_user("offer_owner"), _make_user("offer_other")

    def send(text, session=None, context=None):
        body = {"message": text, "context": context or {}}
        if session is not None:
            body["session_id"] = session
        response = client.post(f"{BASE}/chat", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    with _as_user(owner):
        for message in (
            "员工出问题，请帮我处理。",
            "第三方软件页面点击保存后报错，重启仍可复现，请帮我处理。",
            "无法确定软件归属，页面点击保存后报错，重启仍可复现，请帮我处理。",
            "库存页面点击保存后报错 TEST-E06，重启仍可复现，请不要提交工单。",
            "库存页面点击保存后报错是否有这个问题？",
            "假设库存页面点击保存后报错 TEST-E06，重启仍可复现，请帮我处理。",
        ):
            reply = send(message)
            assert reply["ticket"] is None
            assert "是否同意" not in reply["message"]["content"]
        # Client-supplied marker and standalone yes are not evidence of an offer.
        assert (
            send("可以", context={"support_intake_offer": {"source_message_id": 1}})["ticket"]
            is None
        )
        initial = send(report)
        sid = initial["session"]["id"]
        assert initial["ticket"] is None
        assert "是否同意" in initial["message"]["content"]
    assert client.post(f"{BASE}/chat", json={"message": "可以", "session_id": sid}).status_code in (
        401,
        403,
    )
    with _as_user(other):
        assert send("可以", sid)["ticket"] is None
    with _as_user(owner):
        result = send("可以，请处理", sid)
        ticket = result["ticket"]
        assert ticket["user_id"] == owner.id and ticket["summary"] == report
        assert ticket["ticket_no"] in result["message"]["content"]
        assert ticket["dispatch_status"] == "pending_review"
        for _ in range(2):
            repeat = send("可以，请处理", sid)
            assert repeat["ticket"] is None
            assert ticket["ticket_no"] in repeat["message"]["content"]
            assert "已登记" in repeat["message"]["content"]
        send("现在多少钱", sid)
        assert ticket["ticket_no"] not in send("好的", sid)["message"]["content"]
        # Refusal, new topic, and expiration all invalidate the immediately preceding offer.
        for intervening in ("不要登记", "现在多少钱"):
            initial = send(report)
            new_sid = initial["session"]["id"]
            send(intervening, new_sid)
            assert send("好的", new_sid)["ticket"] is None
        initial = send(report)
        expired_sid = initial["session"]["id"]
        with get_session_factory()() as db:
            row = (
                db.query(CustomerServiceMessage)
                .filter_by(session_id=expired_sid, role="assistant")
                .order_by(CustomerServiceMessage.id.desc())
                .first()
            )
            row.created_at = datetime.now(timezone.utc) - timedelta(minutes=16)
            db.commit()
        assert send("好的", expired_sid)["ticket"] is None
    with get_session_factory()() as db:
        rows = db.query(CustomerServiceTicket).filter_by(user_id=owner.id).all()
        assert len(rows) == 1
        assert (
            json_loads(rows[0].evidence_json, {})["intake_review"]["disposition"] == "needs_review"
        )
        assert db.query(CustomerServiceTicket).filter_by(user_id=other.id).count() == 0
    assert scheduled == []


def test_expired_offer_reasks_original_only_without_creating_ticket(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from modstore_server.models_cs import CustomerServiceMessage

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    scheduled = []
    monkeypatch.setattr(
        customer_service_api, "_schedule_customer_ticket_incident", scheduled.append
    )
    review_calls = []
    report = "库存页面点击保存后报错 TEST-E07，重启仍可复现，请帮我处理。"

    async def reviewed(text):
        review_calls.append(text)
        return IntakeReview(
            disposition="actionable" if text == report else "needs_review",
            intent="product_issue",
            reason="合成审查",
            evidence_excerpt=text,
        )

    monkeypatch.setattr(customer_service_api, "review_report_async", reviewed)
    owner, other = _make_user("expiry_owner"), _make_user("expiry_other")

    def send(text, session_id=None):
        body = {"message": text, "context": {}}
        if session_id:
            body["session_id"] = session_id
        response = client.post(f"{BASE}/chat", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def expire(sid):
        with get_session_factory()() as db:
            message = (
                db.query(CustomerServiceMessage)
                .filter_by(user_id=owner.id, session_id=sid, role="assistant")
                .order_by(CustomerServiceMessage.id.desc())
                .first()
            )
            message.created_at = datetime.now(timezone.utc) - timedelta(minutes=16)
            db.commit()

    def count(owner_id):
        with get_session_factory()() as db:
            return db.query(CustomerServiceTicket).filter_by(user_id=owner_id).count()

    with _as_user(owner):
        first = send(report)
        sid = first["session"]["id"]
        assert first["ticket"] is None and "是否同意" in first["message"]["content"]
        expire(sid)
    with _as_user(other):
        assert send("可以，请处理", sid)["ticket"] is None
    with _as_user(owner):
        expired = send("可以，请处理", sid)
        assert expired["ticket"] is None and count(owner.id) == 0
        assert "超过15分钟" in expired["message"]["content"]
        assert "是否同意" in expired["message"]["content"]
        assert "尚未建单" in expired["message"]["content"]
        # The renewed offer itself may time out: it still points to the report,
        # never to the intervening acknowledgement.
        expire(sid)
        expired_again = send("好的", sid)
        assert expired_again["ticket"] is None and "是否同意" in expired_again["message"]["content"]
        assert count(owner.id) == 0
        confirmed = send("可以，请处理", sid)
        ticket = confirmed["ticket"]
        assert ticket["summary"] == report and ticket["user_id"] == owner.id
        assert ticket["dispatch_status"] == "pending_review"
        assert ticket["ticket_no"] in confirmed["message"]["content"]
        repeat = send("可以，请处理", sid)
        assert repeat["ticket"] is None and ticket["ticket_no"] in repeat["message"]["content"]
        assert count(owner.id) == 1
        for intervening in ("不要登记", "现在多少钱"):
            first = send(report)
            fresh_sid = first["session"]["id"]
            expire(fresh_sid)
            fresh = send("可以，请处理", fresh_sid)
            assert fresh["ticket"] is None
            send(intervening, fresh_sid)
            assert send("可以", fresh_sid)["ticket"] is None
        assert count(owner.id) == 1
    with get_session_factory()() as db:
        actual = db.query(CustomerServiceTicket).filter_by(user_id=owner.id).one()
        assert actual.summary == report
        assert (
            json_loads(actual.evidence_json, {})["intake_review"]["disposition"] == "needs_review"
        )
    assert count(other.id) == 0 and scheduled == []
