"""Host engineering reads are scoped to the exact admitted ticket and session."""

from __future__ import annotations

from copy import deepcopy

import pytest
from fastapi import HTTPException

from app.application import market_account
from app.application.employee_runtime import engineering_ticket, management_skills

_PAYLOAD = {"action": "read_assigned_ticket", "architecture": {"ticket_id": 17}}
_SNAPSHOT = {
    "source": "customer_ticket_engineering_intake",
    "ticket_id": 17,
    "ticket_no": "CS-synthetic",
    "status": "processing",
    "lock_version": 2,
    "title": "库存管理 · 报错",
    "summary": "仅测试技术摘要",
    "can_prepare_repair": True,
    "read_only": True,
}


@pytest.fixture
def upstream(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        management_skills, "verify_management_call", lambda *args: deepcopy(_PAYLOAD)
    )
    monkeypatch.setattr(
        engineering_ticket, "_session_for_actor", lambda context: "fixture-session"
    )
    monkeypatch.setattr(
        market_account, "session_market_token", lambda sid: "fixture-token"
    )

    async def transport(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return deepcopy(_SNAPSHOT)

    monkeypatch.setattr(market_account, "_proxy_json", transport)
    return calls


def invoke():
    from app.utils.async_runtime import run_coroutine_sync

    return run_coroutine_sync(
        engineering_ticket.read_assigned_ticket(
            "top-architect", "synthetic read", deepcopy(_PAYLOAD), {}
        )
    )


def test_uses_only_original_exact_admin_session_and_returns_no_token(upstream):
    assert invoke() == _SNAPSHOT
    [(method, path, kwargs)] = upstream
    assert (method, path) == (
        "GET",
        "/api/customer-service/tickets/17/engineering-intake",
    )
    assert kwargs["authorization"] == "fixture-token"
    assert kwargs["sensitive"] is True


@pytest.mark.parametrize(
    "key", ["customer_id", "raw_ticket", "approval", "source_body"]
)
def test_rejects_response_widened_beyond_safe_snapshot(key):
    with pytest.raises(ValueError):
        engineering_ticket._checked_snapshot({**_SNAPSHOT, key: "private"}, 17)


@pytest.mark.parametrize(
    "change",
    [
        {"ticket_id": 18},
        {"ticket_id": True},
        {"lock_version": -1},
        {"read_only": False},
        {"status": "expired"},
        {"status": "open"},
    ],
)
def test_rejects_inconsistent_read_receipt(change):
    with pytest.raises(ValueError):
        engineering_ticket._checked_snapshot({**_SNAPSHOT, **change}, 17)


def test_original_other_ticket_denies_before_network(upstream, monkeypatch):
    monkeypatch.setattr(
        management_skills,
        "verify_management_call",
        lambda *args: {
            **_PAYLOAD,
            "architecture": {"ticket_id": 18},
        },
    )
    with pytest.raises(PermissionError):
        invoke()
    assert upstream == []


def test_no_token_denies_without_borrowing_another_session(upstream, monkeypatch):
    monkeypatch.setattr(market_account, "session_market_token", lambda sid: "")
    monkeypatch.setattr(
        market_account,
        "latest_session_market_token",
        lambda *a: pytest.fail("borrowed session"),
    )
    with pytest.raises(PermissionError):
        invoke()
    assert upstream == []


def test_revoked_service_response_never_becomes_success(upstream, monkeypatch):
    async def denied(*a, **kw):
        raise HTTPException(409)

    monkeypatch.setattr(market_account, "_proxy_json", denied)
    with pytest.raises(HTTPException):
        invoke()


def test_original_authorization_is_checked_again_after_response(upstream, monkeypatch):
    sessions = iter(["fixture-session", "changed"])
    monkeypatch.setattr(
        engineering_ticket, "_session_for_actor", lambda _: next(sessions)
    )
    with pytest.raises(PermissionError):
        invoke()


def test_independent_readback_matches_original_receipt_and_rejects_drift(
    upstream, monkeypatch
):
    params = {
        "employee_id": "top-architect",
        "task": "synthetic read",
        "input": _PAYLOAD,
    }
    fact = {
        "ok": True,
        "status": "ticket_read",
        "ticket": deepcopy(_SNAPSHOT),
        "read_only": True,
        "side_effects": [],
    }
    output = {
        "success": True,
        "employee_id": "top-architect",
        "data": {
            "success": True,
            "employee_id": "top-architect",
            "result": {
                "task": params["task"],
                "handlers": ["direct_python"],
                "outputs": [{"handler": "direct_python", "ok": True, "output": fact}],
            },
        },
    }
    assert engineering_ticket.verify_ticket_receipt(params, output, {}) == _SNAPSHOT
    changed = deepcopy(output)
    changed["data"]["result"]["outputs"][0]["output"]["ticket"]["lock_version"] = 1
    assert engineering_ticket.verify_ticket_receipt(params, changed, {}) is None


def test_mixed_handler_is_not_a_ticket_reader(upstream, monkeypatch):
    from app.utils.async_runtime import run_coroutine_sync

    with pytest.raises(PermissionError):
        run_coroutine_sync(
            engineering_ticket.read_assigned_ticket(
                "top-architect",
                "synthetic read",
                {**_PAYLOAD, "handler": "specialized"},
                {},
            )
        )
    assert upstream == []
