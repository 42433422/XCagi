"""Public company question on actual normal consultation routes, synthetic user."""
import pytest

from modstore_server import customer_service_api
from modstore_server.models import get_session_factory
from modstore_server.models_cs import CustomerServiceTicket
from modstore_server.xiaoc_cs_ssot import public_after_sales_guide
from tests.test_customer_service_api import _as_user, _make_user

QUESTIONS = (
    "你们是什么公司？",
    "请介绍一下成都修茈科技",
    "你们是不是无人AI公司？",
    "贵公司的产品叫什么？",
)


def test_company_public_guide_exact_questions_only():
    for query in QUESTIONS:
        guide = public_after_sales_guide(query)
        assert guide["topic"] == "company"
        assert "XCAGI" in guide["text"] and "负责人审批" in guide["text"]
    for query in (
        "你们是什么公司？我安装报错，请开个售后工单。",
        "介绍一下你们公司并帮我授权员工。",
        "你们是什么公司，软件多少钱？",
    ):
        assert public_after_sales_guide(query) is None


def test_actual_consultation_does_not_create_ticket(client, monkeypatch):
    async def no_review(*args, **kwargs):
        pytest.fail("company FAQ must not invoke issue review")

    monkeypatch.setattr(customer_service_api, "review_report_async", no_review)
    monkeypatch.setattr(
        customer_service_api, "_schedule_customer_ticket_incident",
        lambda *_: pytest.fail("company FAQ must not schedule a ticket"),
    )
    owner = _make_user("synthetic_company_faq")
    sid = None
    with _as_user(owner):
        for query in QUESTIONS:
            res = client.post("/api/customer-service/chat", json={"message":query,"session_id":sid})
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["ticket"] is None and body["intent"]["need_ticket"] is False
            message = body["message"]["content"]
            assert "XCAGI" in message and "负责人审批" in message
            sid = body["session"]["id"]
    with get_session_factory()() as db:
        assert db.query(CustomerServiceTicket).filter_by(user_id=owner.id).count() == 0


def test_public_site_company_answer_avoids_model(client, monkeypatch):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_resolve_corp_credentials",
                        lambda *_: pytest.fail("company FAQ must not need a model"))
    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    for page in ("solutions","home"):
        for query in QUESTIONS:
            res = client.post("/api/agent/butler/corp-chat", json={
                "page_id":page,"messages":[{"role":"user","content":query}],
            })
            assert res.status_code == 200,res.text
            content = res.json()["content"]
            assert "XCAGI" in content and "负责人审批" in content
