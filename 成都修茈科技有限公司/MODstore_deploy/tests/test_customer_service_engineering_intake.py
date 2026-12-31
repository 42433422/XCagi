"""Actual customer chat → assigned administrator → safe R&D intake snapshot."""

from __future__ import annotations

from uuid import uuid4

from modstore_server import customer_service_api
from modstore_server.customer_ticket_intake_review import IntakeReview
from modstore_server.models import get_session_factory
from modstore_server.models_cs import CustomerServiceTicket
from tests.test_customer_service_api import (
    _as_user,
    _grant_permanent_purchase,
    _make_user,
)

BASE = "/api/customer-service"


def test_customer_original_assigned_ticket_engineering_summary(client, monkeypatch):
    customer = _make_user("engineering_customer")
    current = _make_user("engineering_assignee", admin=True)
    other = _make_user("engineering_other_admin", admin=True)
    _grant_permanent_purchase(customer.id)
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    monkeypatch.setattr(
        customer_service_api, "_schedule_customer_ticket_incident", lambda _: None
    )

    async def review(text):
        if "缺少" in text:
            return IntakeReview(disposition="needs_review", reason="合成审核：缺少事实")
        return IntakeReview(
            disposition="actionable",
            intent="product_issue",
            reason="合成审核：现象明确",
            evidence_excerpt="库存管理点击保存后报错",
        )

    monkeypatch.setattr(customer_service_api, "review_report_async", review)

    def create(text):
        with _as_user(customer):
            response = client.post(
                f"{BASE}/chat", json={"message": text, "context": {}}
            )
            assert response.status_code == 200, response.text
            return response.json()["ticket"]

    def assign(ticket):
        with _as_user(current):
            assigned = client.post(
                f"{BASE}/tickets/{ticket['id']}/assign",
                json={
                    "assignee_id": current.id,
                    "reason": "合成研发验收指派",
                },
            )
            assert assigned.status_code == 200, assigned.text

    ticket = create(
        "库存管理点击保存后报错，重启仍可复现。请提交客服工单。备注 SYNTHETIC-PRIVATE-ONLY。"
    )
    url = f"{BASE}/tickets/{ticket['id']}"
    with _as_user(customer):
        assert client.get(f"{url}/engineering-intake").status_code in {401, 403}
    with _as_user(current):
        assert client.get(f"{url}/engineering-intake").status_code == 404
    assign(ticket)
    with _as_user(other):
        assert client.get(f"{url}/engineering-intake").status_code == 404
    with _as_user(current):
        pre = client.get(f"{url}/engineering-intake")
        assert pre.status_code == 200, pre.text
        first = pre.json()
        assert first["status"] == "open" and first["can_prepare_repair"] is False
        accepted = client.post(f"{url}/accept", json={"reason": "合成原受理验收"})
        assert accepted.status_code == 200, accepted.text
        read = client.get(f"{url}/engineering-intake")
        assert read.status_code == 200, read.text
        receipt = read.json()
        assert (
            receipt["ticket_id"] == ticket["id"]
            and receipt["ticket_no"] == ticket["ticket_no"]
        )
        assert (
            receipt["status"] == "processing" and receipt["can_prepare_repair"] is True
        )
        assert receipt["lock_version"] > first["lock_version"]
        assert (
            receipt["read_only"] is True and "SYNTHETIC-PRIVATE-ONLY" not in read.text
        )
        assert set(receipt) == {
            "source",
            "ticket_id",
            "ticket_no",
            "status",
            "lock_version",
            "title",
            "summary",
            "can_prepare_repair",
            "read_only",
        }
        assert client.get(f"{url}/engineering-intake").json() == receipt
        revoked = client.post(
            f"{url}/dispatch-revoke",
            json={
                "request_id": str(uuid4()),
                "note": "合成撤销研发派发验收",
            },
        )
        assert revoked.status_code == 200, revoked.text
        assert client.get(f"{url}/engineering-intake").status_code == 409

    unresolved = create("库存管理无法保存，缺少明确复现资料。请提交客服工单。")
    assign(unresolved)
    with _as_user(current):
        assert (
            client.get(
                f"{BASE}/tickets/{unresolved['id']}/engineering-intake"
            ).status_code
            == 409
        )
    with get_session_factory()() as db:
        db.get(CustomerServiceTicket, unresolved["id"]).status = "expired"
        db.commit()
    with _as_user(current):
        assert (
            client.get(
                f"{BASE}/tickets/{unresolved['id']}/engineering-intake"
            ).status_code
            == 409
        )
