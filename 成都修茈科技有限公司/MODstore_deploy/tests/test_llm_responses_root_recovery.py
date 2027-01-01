"""Regression tests for gateway refusal and orphan-settling root recovery."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from modstore_server import llm_api
from modstore_server import llm_client_requests as ledger
from modstore_server import llm_responses as responses
from modstore_server.db.llm_chat import LlmCallLog, LlmClientRequest
from modstore_server.infrastructure import http_clients
from modstore_server.llm_key_resolver import chat_route_token
from tests.platform_model_support import isolated as isolated
from tests.test_llm_client_requests import db as db
from tests.test_openai_responses import COUNTERS, KEY, _request, _request_state, _set_vendor
from tests.test_openai_responses import billed as billed

DIGEST = hashlib.sha256(b"payload").hexdigest()

_WINDOW = {
    "type": "exceeded_current_quota_error",
    "message": "You've reached your 5-hour usage limit. Your quota will reset when the current "
    "5-hour window ends. To continue now, purchase extra usage or upgrade your plan: "
    "https://www.kimi.com/settings/subscription?tab=quota",
}


def _wrapped_limit(**changes):
    return "litellm.RateLimitError: RateLimitError: OpenAIException - " + json.dumps(
        {"error": {**_WINDOW, **changes}}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {**COUNTERS, "x-litellm-attempted-fallbacks": "1"}])
async def test_unproven_quota_cools_only_new_requests_for_same_account_route(
    billed, db, headers, caplog
):
    _set_vendor(billed, "moonshot")
    billed.update(status=429, headers=headers, error_message=_wrapped_limit())
    for _ in range(2):
        with pytest.raises(HTTPException) as pending:
            await billed["call"]()
        assert pending.value.status_code == 409 and pending.value.detail["state"] == "settling"
    assert await _request_state(db) == {"client_request_id": KEY, "state": "settling"}
    assert "single_attempt=False" in caplog.text and "subscription?tab=quota" not in caplog.text
    fresh = KEY + "-new"
    with pytest.raises(HTTPException) as denied:
        await billed["call"](key=fresh)
    assert denied.value.status_code == 429 and int(denied.value.headers["Retry-After"]) > 0
    assert denied.value.detail["code"] == "MODEL_CONCURRENCY_SATURATED"
    assert denied.value.detail["scope"] == "model" and denied.value.detail["dispatched"] is False
    assert denied.value.detail["reason"] == "quota_cooldown"
    assert ledger.lookup(db, 7, fresh, 90) == "not_found"
    assert len(billed["requests"]) == 1
    billed["wallet"].preauthorize.assert_awaited_once()
    billed["wallet"].release.assert_not_awaited()
    billed["wallet"].settle.assert_not_awaited()
    billed.update(status=200, headers=COUNTERS)
    route = billed["route"]
    token = chat_route_token(route, 8, runtime_contract=billed["contract"])
    assert (await billed["call"](key=fresh, uid=8, token=token)).status_code == 200
    billed["route"] = replace(route, key_source="user_override")
    assert (await billed["call"](key=fresh)).status_code == 200
    billed["route"] = replace(route, config_revision="revision-b")
    assert (await billed["call"](key=KEY + "-revised")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,confirmed",
    [
        ({"error": {"message": _wrapped_limit()}}, True),
        ({"error": {"message": _WINDOW["message"]}}, True),
        ({"error": {**_WINDOW, "message": "Localized rejection"}}, True),
        ({"error": {"message": _wrapped_limit(type="other")}}, False),
        ({"error": {"message": _wrapped_limit(usage={"output_tokens": 2})}}, False),
        ({"error": _WINDOW, "output": [{"type": "message"}]}, False),
    ],
)
async def test_typed_quota_requires_no_generation_and_confirmed_release(
    billed, db, body, confirmed
):
    _set_vendor(billed, "moonshot")
    billed.update(status=429, headers=COUNTERS, error_body=body)
    if confirmed:
        result = await billed["call"]()
        assert result.status_code == 429
        receipt = await _request_state(db)
        assert receipt["state"] == "completed"
        assert receipt["rejection"]["code"] == "CODEX_UPSTREAM_QUOTA_EXHAUSTED"
        assert receipt["rejection"]["billing_status"] == "released"
        billed["wallet"].release.assert_awaited_once()
    else:
        with pytest.raises(HTTPException) as error:
            await billed["call"]()
        assert error.value.status_code == 409 and error.value.detail["state"] == "settling"
        billed["wallet"].release.assert_not_awaited()
    billed["wallet"].settle.assert_not_awaited()
    assert len(billed["requests"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", ["0.05", "unavailable", "0"])
async def test_window_limit_conflicting_cost_or_missing_release_never_replays(billed, db, cost):
    _set_vendor(billed, "moonshot")
    billed.update(
        status=429,
        headers={**COUNTERS, "x-litellm-response-cost": cost},
        error_message=_wrapped_limit(),
    )
    billed["wallet"].release.side_effect = TimeoutError("lost release receipt")
    with pytest.raises(HTTPException) as error:
        await billed["call"]()
    assert error.value.status_code == 409
    assert await _request_state(db) == {"client_request_id": KEY, "state": "settling"}
    assert billed["wallet"].release.await_count == int(cost == "0")
    billed["wallet"].settle.assert_not_awaited()
    assert len(billed["requests"]) == 1


def _hold_map(hold_no: str, request_id: str, status: str, amount: str = "0.05") -> dict:
    return {
        "hold_no": hold_no,
        "request_id": request_id,
        "status": status,
        "amount": amount,
        "provider": "litellm",
        "model": "account-model",
    }


def _seed_unbilled(
    db, *, age_hours: float | None, attempts: int = 1
) -> tuple[str, LlmClientRequest]:
    outcome, row = ledger.begin(db, 7, KEY, DIGEST, 1800)
    assert outcome == "run"
    row.attempts = attempts
    ledger.mark_settling(db, row)
    if age_hours is not None:
        row.updated_at = datetime.now(UTC) - timedelta(hours=age_hours)
    db.commit()
    db.expire_all()
    return ledger.attempt_request_id(7, KEY, attempts), row


def _patch_wallet_journal(monkeypatch, entries: list[dict]) -> None:
    payload = {"total": len(entries), "transactions": entries}
    client = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: payload))
    )
    monkeypatch.setattr(http_clients, "get_java_client", lambda: client)
    return client


def _bridge_error(message: str, *, body=None, headers=None) -> Exception:
    exc = Exception(message)
    exc.status_code = 403
    exc.message = message
    exc.body = body
    if headers is not None:
        exc.response = SimpleNamespace(headers=headers, status_code=403)
    return exc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_exc,expected_code",
    [
        pytest.param(
            _bridge_error(
                'litellm.APIError: OpenAIException - {"error":{"code":"permission_denied_error","message":"Model is not permitted for this subscription"}}'
            ),
            ledger.UPSTREAM_REFUSED,
            id="lite-llm-permission-denied-no-counters",
        ),
        pytest.param(
            _bridge_error(
                'litellm.PermissionDeniedError: VolcEngineException - {"error":{"code":"AccountOverdueError","message":"account has an overdue balance"}}',
                headers=COUNTERS,
            ),
            ledger.UPSTREAM_ACCOUNT_OVERDUE,
            id="lite-llm-overdue-embedded-json",
        ),
        pytest.param(
            _bridge_error(
                "Error code: 403 - account has an overdue balance",
                body={
                    "error": {
                        "code": "AccountOverdueError",
                        "message": "account has an overdue balance",
                    }
                },
            ),
            ledger.UPSTREAM_REFUSED,
            id="bridge-overdue-text-without-proxy-counters",
        ),
    ],
)
async def test_litellm_bridge_refusals_release_and_terminate(
    billed, db, monkeypatch, error_exc, expected_code
):
    async def fail_open(self, _body):
        self.attempts += 1
        raise error_exc

    monkeypatch.setattr(responses.ResponsesTransport, "open", fail_open)
    result = await billed["call"]()
    assert result.status_code == 403
    detail = json.loads(result.body)["detail"]
    if expected_code == ledger.UPSTREAM_ACCOUNT_OVERDUE:
        assert detail["code"] == ledger.UPSTREAM_ACCOUNT_OVERDUE and detail["retry_safe"] is True
    else:
        assert detail["code"] == ledger.UPSTREAM_REFUSED and detail["retry_safe"] is True
    billed["wallet"].release.assert_awaited_once()
    billed["wallet"].settle.assert_not_awaited()
    assert await _request_state(db) == {
        "client_request_id": KEY,
        "state": "failed",
        "retry_safe": True,
    }


@pytest.mark.asyncio
async def test_refusal_release_never_applied_recovers_via_held_readback_and_retry(billed, db):
    """If release failed before reaching the wallet, later polls retry release idempotently."""
    billed.update(
        status=403,
        error_body={"error": {"code": "permission_denied_error", "message": "permission denied"}},
    )
    billed["wallet"].release.side_effect = TimeoutError("wallet timeout before apply")
    with pytest.raises(HTTPException) as error:
        await billed["call"]()
    assert error.value.status_code == 409
    billed["wallet"].release.side_effect = None

    request_id = ledger.attempt_request_id(7, KEY, 1)
    billed["wallet"].read_hold.return_value = _hold_map("wallet-hold-7", request_id, "held")
    first = await _request_state(db)
    assert first == {"client_request_id": KEY, "state": "settling"}
    assert billed["wallet"].release.await_count >= 2  # live attempt + verified retry

    billed["wallet"].read_hold.return_value = _hold_map("wallet-hold-7", request_id, "released")
    assert await _request_state(db) == {
        "client_request_id": KEY,
        "state": "failed",
        "retry_safe": True,
    }
    assert ledger.lookup(db, 7, KEY, 90) == "failed"
    assert db.query(LlmCallLog).count() == 0


@pytest.mark.asyncio
async def test_pre_dispatch_preauth_timeout_recovers_immediately(billed, db, monkeypatch):
    """A lost preauth response never dispatched the model; orphan hold is released on first poll."""
    billed["wallet"].preauthorize.side_effect = HTTPException(503, "gateway timeout")
    with pytest.raises(HTTPException):
        await billed["call"]()
    billed["wallet"].preauthorize.side_effect = None
    db.query(LlmClientRequest).filter_by(user_id=7, client_request_id=KEY).update(
        {LlmClientRequest.updated_at: datetime.now(UTC) - timedelta(seconds=45)},
        synchronize_session=False,
    )
    db.commit()
    db.expire_all()
    request_id = ledger.attempt_request_id(7, KEY, 1)
    _patch_wallet_journal(
        monkeypatch,
        [
            {
                "txn_type": "ai_preauth",
                "reference_no": request_id,
                "order_no": "AIH-lost-preauth",
            }
        ],
    )
    billed["wallet"].gateway = SimpleNamespace(target_base_url=lambda: "http://wallet.test")
    billed["wallet"].read_hold.side_effect = [
        _hold_map("AIH-lost-preauth", request_id, "held"),
        _hold_map("AIH-lost-preauth", request_id, "released"),
    ]
    state = await _request_state(db)
    assert state == {"client_request_id": KEY, "state": "failed", "retry_safe": True}
    released = billed["wallet"].release.await_args.args[1]
    assert released.hold_no == "AIH-lost-preauth"


@pytest.mark.asyncio
async def test_overdue_empty_receipt_orphan_is_reconciled_by_wallet_not_receipt_missing(
    db, billed, monkeypatch
):
    """Legacy 2h+ old empty settling rows locate wallet holds and settle to failed, never receipt_missing."""
    request_id, _ = _seed_unbilled(db, age_hours=3)
    assert ledger.lookup(db, 7, KEY, 90) == "receipt_missing"  # before recovery, pure projection
    _patch_wallet_journal(
        monkeypatch,
        [
            {
                "txn_type": "ai_preauth",
                "reference_no": request_id,
                "order_no": "AIH-orphan-9",
            }
        ],
    )
    billed["wallet"].gateway = SimpleNamespace(target_base_url=lambda: "http://wallet.test")
    billed["wallet"].read_hold.side_effect = [
        _hold_map("AIH-orphan-9", request_id, "held", "0.10"),
        _hold_map("AIH-orphan-9", request_id, "released", "0.10"),
    ]
    state = await _request_state(db)
    assert state == {"client_request_id": KEY, "state": "failed", "retry_safe": True}
    row = db.query(LlmClientRequest).filter_by(user_id=7, client_request_id=KEY).one()
    assert row.state == "failed" and row.done_json is None


@pytest.mark.asyncio
async def test_overdue_orphan_never_marks_retry_safe_when_settled_unreachable_or_concurrently_changed(
    db, billed, monkeypatch
):
    request_id, _ = _seed_unbilled(db, age_hours=3)
    billed["wallet"].gateway = SimpleNamespace(target_base_url=lambda: "http://wallet.test")

    # 1. Settled in wallet: customer was charged; never claim retry_safe or release.
    _patch_wallet_journal(
        monkeypatch,
        [{"txn_type": "ai_preauth", "reference_no": request_id, "order_no": "AIH-settled"}],
    )
    billed["wallet"].read_hold.return_value = _hold_map("AIH-settled", request_id, "settled")
    settled = await _request_state(db)
    assert settled["state"] != "failed" and not settled.get("retry_safe")
    billed["wallet"].release.assert_not_awaited()

    # 2. Wallet journal unreachable: never conclude that no hold exists.
    monkeypatch.setattr(
        http_clients,
        "get_java_client",
        lambda: SimpleNamespace(get=AsyncMock(side_effect=httpx.ConnectError("down"))),
    )
    billed["wallet"].release.reset_mock()
    unreachable = await _request_state(db)
    assert not unreachable.get("retry_safe")
    billed["wallet"].release.assert_not_awaited()

    # 3. Young in-flight settling row: never touch its hold while execution window is open.
    db.query(LlmClientRequest).filter_by(user_id=7, client_request_id=KEY).delete()
    db.commit()
    key_young = "young-in-flight"
    outcome, row = ledger.begin(db, 7, key_young, DIGEST, 1800)
    assert outcome == "run"
    ledger.mark_settling(db, row)
    db.commit()
    client = SimpleNamespace(get=AsyncMock())
    monkeypatch.setattr(http_clients, "get_java_client", lambda: client)
    endpoint = next(
        route.endpoint
        for route in llm_api.router.routes
        if getattr(route, "path", None) == "/api/llm/chat/requests/{client_request_id}"
    )
    young = await endpoint(_request(""), key_young, db, SimpleNamespace(id=7))
    assert young["state"] == "settling" and not young.get("retry_safe")
    client.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_settlement_draft_is_never_overwritten_by_orphan_cleanup(
    db, billed, monkeypatch
):
    request_id, row = _seed_unbilled(db, age_hours=3)
    hold_no = "AIH-race"
    _patch_wallet_journal(
        monkeypatch,
        [{"txn_type": "ai_preauth", "reference_no": request_id, "order_no": hold_no}],
    )
    billed["wallet"].gateway = SimpleNamespace(target_base_url=lambda: "http://wallet.test")
    draft_receipt = {
        "operation": "responses",
        "client_request_id": KEY,
        "request_id": request_id,
        "hold_no": hold_no,
        "billed": True,
        "charge_amount": "0.05",
        "wire": {"response": {"id": "resp-late"}},
        "headers": {},
    }

    async def racing_release(*_args):
        locked = ledger.lock_request(db, 7, KEY)
        ledger.prepare_settlement(db, locked, draft_receipt)
        return {}

    billed["wallet"].read_hold.side_effect = [
        _hold_map(hold_no, request_id, "held"),
        _hold_map(hold_no, request_id, "released"),
    ]
    billed["wallet"].release.side_effect = racing_release
    state = await _request_state(db)
    assert state["state"] == "settling"
    current = db.query(LlmClientRequest).filter_by(user_id=7, client_request_id=KEY).one()
    assert current.state == "settling" and "pending_settlement" in current.done_json


@pytest.mark.asyncio
async def test_orphan_hold_lookup_pages_beyond_first_page_and_stops(db, billed, monkeypatch):
    request_id, _ = _seed_unbilled(db, age_hours=3)
    unrelated = [
        {"txn_type": "ai_preauth", "reference_no": f"cr-other-{i}", "order_no": f"AIH-other-{i}"}
        for i in range(200)
    ]
    target = [{"txn_type": "ai_preauth", "reference_no": request_id, "order_no": "AIH-on-page-1"}]

    def page(_url, *, params=None, **_kwargs):
        offset = (params or {}).get("offset", 0)
        data = unrelated if offset == 0 else (target if offset == 200 else unrelated)
        return SimpleNamespace(status_code=200, json=lambda: {"total": 20000, "transactions": data})

    client = SimpleNamespace(get=AsyncMock(side_effect=page))
    monkeypatch.setattr(http_clients, "get_java_client", lambda: client)
    billed["wallet"].gateway = SimpleNamespace(target_base_url=lambda: "http://wallet.test")
    billed["wallet"].read_hold.side_effect = [
        _hold_map("AIH-on-page-1", request_id, "held"),
        _hold_map("AIH-on-page-1", request_id, "released"),
    ]
    state = await _request_state(db)
    assert state == {"client_request_id": KEY, "state": "failed", "retry_safe": True}
    assert client.get.await_count == 3
