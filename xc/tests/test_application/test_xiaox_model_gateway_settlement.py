"""Xiaox provider retries, deadlines and settlement."""

import json
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import anyio
import httpx
import pytest
from fastapi import HTTPException

from app.infrastructure.billing import model_usage as ledger
from app.infrastructure.xiaox import model_gateway
from app.infrastructure.xiaox.model_gateway import (
    MODEL_PATH,
    ModelRequestTimeout,
    model_request_deadline,
    model_request_timeout_seconds,
    request_remaining,
)
from tests.fixtures import xiaox_model_gateway as provider
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import qualify_gateway_route, use_model_transport
from tests.fixtures.xiaox_model_gateway import gateway as gateway
from tests.fixtures.xiaox_model_gateway import post
from tests.test_application.test_xiaox_model_gateway import (
    _deny_below_context_budget,
    _first_attempt,
)


@pytest.mark.parametrize("failure, count", [("connect", 3), ("rate_limit", 2)])
def test_unissued_attempts_share_route_deadline_and_charge_once(gateway, failure, count):
    client, store, calls, response, app = gateway
    deadline = store.binding.metadata["deadline_at"]

    def flaky(request):
        if len(calls) < count:
            raise httpx.ConnectError("no connection", request=request)
        return httpx.Response(200, json=response)

    if failure == "connect":
        provider.mock(app, calls, flaky)
    else:
        provider.rate_limit(app, calls, response, retry_after="0")
    assert post(client).status_code == 200
    assert len(calls) == count and len({str(call.url) for call in calls}) == 1
    assert store.binding.metadata["deadline_at"] == deadline
    attempts = list(store.binding.metadata["model_requests"].values())
    assert [item["state"] for item in attempts] == ["failed"] * (count - 1) + ["completed"]
    assert [item["attempt"] for item in attempts] == list(range(1, count + 1))
    assert len({item["request_group"] for item in attempts}) == 1
    assert all(item["diagnostic"]["outcome"] == "not_started" for item in attempts[:-1])
    if failure == "rate_limit":
        assert attempts[0]["diagnostic"]["failure_kind"] == "rate_limited"
    assert len(store.run.llm_calls) == count and ledger.get_model_wallet("71")["balance_units"] == 98
    assert not {"runtime_failure_kind", "runtime_failure_stage", "runtime_failure_reason"} & store.run.metadata.keys()


def _failed_reply(failure, message):
    def respond(request):
        if failure == "read_timeout":
            raise httpx.ReadTimeout(message, request=request)
        return httpx.Response(403 if failure == "forbidden" else 503)
    return respond


@pytest.mark.parametrize("failure", ["read_timeout", "http_503"])
def test_uncertain_provider_failure_never_replays_request(gateway, failure):
    client, store, calls, _, app = gateway

    provider.mock(app, calls, _failed_reply(failure, "receipt lost"))
    assert post(client).status_code == 502 and len(calls) == 1
    provider.assert_replay_blocked(gateway)
    assert store.run.metadata["runtime_failure_kind"] in {
        "transport_unknown",
        "provider_unavailable",
    }


def test_expired_parent_deadline_blocks_network_and_reservation(gateway):
    client, store, calls, _, _ = gateway
    store.binding.metadata["deadline_at"] = time.time() - 1
    assert post(client).status_code == 408
    assert not calls and not store.binding.metadata.get("model_requests")
    assert ledger.get_model_wallet("71")["balance_units"] == 100


def test_cancellation_between_retries_stops_before_second_provider_attempt(gateway):
    client, store, calls, _, app = gateway
    store.revoke_when(lambda: calls, "task stopped")
    provider.mock(app, calls, lambda _: httpx.Response(429, headers={"retry-after": "0"}))
    assert post(client).status_code == 409 and len(calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert not store.binding.metadata.get("model_reconciliation_required")


def test_sql_model_call_budget_survives_repository_reopen_and_new_generation(
    gateway, trusted_actor, monkeypatch
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from tests.test_application.test_xiaox_binding import make_binding

    monkeypatch.setenv("XCAGI_XIAOX_MAX_MODEL_CALLS", "4")

    client, _, calls, response, app = gateway
    actor = trusted_actor(user_id=71)
    route = replace(app.state.xiaox_model_route, max_model_calls=4)
    store, parent, grant = make_binding(actor, runtime_config=route.runtime_identity())
    inventory_receipts = grant.binding.metadata["model_requests"].copy()
    assert len(inventory_receipts) == 2
    app.state.xiaox_binding_store = store
    app.state.xiaox_model_route = route
    app.state.xiaox_run_id = parent.run_id

    def successful(request):
        assert ledger.get_model_wallet("71")["balance_units"] == 68 - 2 * len(calls)
        calls.append(request)
        return httpx.Response(200, json=response)

    use_model_transport(app, successful)

    def invoke(token):
        return post(client, auth_token=token, model=route.model)

    assert invoke(grant.model_token).status_code == 200
    assert invoke(grant.model_token).status_code == 200
    saved = store.repository.get(parent.run_id)
    metadata = saved.metadata["xiaox_runtime"]
    deadline = metadata["deadline_at"]
    requests = metadata["model_requests"]
    llm_calls = [call.to_dict() for call in saved.llm_calls]
    assert len(requests) == len(llm_calls) == 4
    assert {key: requests[key] for key in inventory_receipts} == inventory_receipts
    assert {item["state"] for item in requests.values()} == {"completed"}

    for new_generation in (False, True):
        store = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
        token = grant.model_token
        if new_generation:
            generation = grant.binding.metadata["generation"]
            store.close(parent.run_id, "waiting_user", generation=generation)
            replacement = store.create(parent.run_id, runtime_config=route.runtime_identity())
            assert replacement.binding.metadata["generation"] == generation + 1
            assert replacement.model_token != token
            token = replacement.model_token
        app.state.xiaox_binding_store = store
        rejected = invoke(token)
        assert rejected.status_code == 429 and "call limit" in rejected.json()["detail"]
        assert len(calls) == 2
        saved = store.repository.get(parent.run_id)
        assert saved.metadata["xiaox_runtime"]["deadline_at"] == deadline
        assert saved.metadata["xiaox_runtime"]["model_requests"] == requests
        assert [call.to_dict() for call in saved.llm_calls] == llm_calls
        assert saved.metadata["reserved_cost_units"] == 0
        assert saved.metadata["ai_cost_units_total"] == 4
        assert ledger.get_model_wallet("71")["balance_units"] == 96
        assert [run.run_id for run in store.repository.list_recent()] == [parent.run_id]


def _platform_receipt(key, usage, *, model, request_id, hold_no):
    return {
        "schema": "xcmax.responses-billing.v1", "provider": "enterprise", "model": model,
        "key_source": "platform", "config_revision": "rev-1", "client_request_id": key,
        "request_id": request_id, "hold_no": hold_no, "billed": True, "charge_amount": "0.02",
        "billing_status": "settled", "usage": usage,
    }


def _attempt_headers(*, upper=False):
    headers = {"X-XCMax-Upstream-Attempts": "1", "X-XCMax-Upstream-Fallbacks": "0"}
    return headers if upper else {k.lower(): v for k, v in headers.items()}


@pytest.fixture
def market_gateway(gateway, monkeypatch):
    client, store, calls, response, app = gateway
    provider.set_route(
        app, store, model="enterprise/local-agent", gateway_kind="market", credential="account-secret",
        route_token="snapshot-secret", config_revision="rev-1", key_source="platform",
    )
    control = {"status": 200, "receipt": True, "attempts": True}
    monkeypatch.setattr(
        "app.infrastructure.billing.model_reservation.reserve_model_usage",
        lambda **kw: pytest.fail("platform request reserved wallet a second time"),
    )

    def handler(request):
        assert ledger.get_model_wallet("71")["balance_units"] == 100
        assert request.headers["authorization"] == "Bearer account-secret"
        assert request.headers["x-xcmax-route-token"] == "snapshot-secret"
        request_id = request.headers["idempotency-key"]
        if len(calls) == 1 and control.get("first_refusal"):
            return httpx.Response(control.get("first_status", 403), headers=control.get("first_headers"),
                                  json={"detail": control["first_refusal"]})
        if control["status"] != 200:
            extra = {"json": control["body"]} if control.get("body") else {}
            return httpx.Response(control["status"], **extra)
        headers = list(_attempt_headers().items()) if control["attempts"] else []
        payload = dict(response)
        if control["receipt"]:
            payload["xcagi"] = _platform_receipt(
                request_id, response["usage"], model=json.loads(request.content)["model"].removeprefix("enterprise/"),
                request_id="platform-" + request_id, hold_no="hold-" + request_id,
            )
        frames = control.get("stream_frames")
        if frames is not None:
            return provider.sse(frames(payload), headers)
        return provider.reply(b'"stream":true' in request.content, payload, headers)

    provider.mock(app, calls, handler)
    return client, store, calls, response, app, control


@pytest.mark.parametrize("stream", [False, True])
def test_account_gateway_uses_platform_settlement_once_and_preserves_task_budget(
    market_gateway, stream
):
    from app.infrastructure.billing.tenant_budget import configure_budget, read_budget

    configure_budget("1", "owner", 32, 0)

    client, store, calls, _, _, _ = market_gateway
    received = post(client, model="enterprise/local-agent", stream=stream)
    assert received.status_code == 200 and "error" not in received.text
    assert len(calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert store.run.metadata["ai_cost_units_total"] == 2
    assert store.run.metadata["reserved_cost_units"] == 0
    entries = ledger.list_model_usage_entries(run_id=store.run.run_id)
    assert len(entries) == 1 and entries[0]["wallet_backend"] == "audit"
    assert entries[0]["metadata"]["usage_scope"] == {
        "tenant_id": "1", "employee_id": "", "task_id": store.run.run_id
    }
    assert store.run.llm_calls[0].total_tokens == 2000

    assert read_budget("1")["settled_units"] == 2
    assert read_budget("1")["reserved_units"] == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("zero_usage", [False, True])
def test_account_missing_settlement_blocks_tools_and_requires_reconciliation(
    market_gateway, stream, zero_usage,
):
    client, store, calls, response, _, control = market_gateway
    control["receipt"] = False
    if zero_usage:
        response["usage"] = dict.fromkeys(response["usage"], 0)
    response["output"] = [provider.tool_call("must-not-run")]
    received = post(client, model="enterprise/local-agent", stream=stream)
    assert received.status_code == (200 if stream else 409)
    assert "must-not-run" not in received.text
    provider.assert_replay_blocked(market_gateway, model="enterprise/local-agent")
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize("status,unknown", [(401, False), (409, True), (502, True)])
def test_account_gateway_distinguishes_nonstarted_rejection_from_pending_receipt(
    market_gateway, status, unknown,
):
    client, store, calls, _, _, control = market_gateway
    control["status"] = status
    received = post(client, model="enterprise/local-agent")
    assert received.status_code == (502 if unknown else status)
    assert len(calls) == 1
    assert bool(store.binding.metadata.get("model_reconciliation_required")) is unknown
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    if unknown:
        provider.assert_replay_blocked(market_gateway, model="enterprise/local-agent")


def test_market_409_records_bounded_upstream_error_for_reconciliation(market_gateway):
    # 409 不能当成确定拒绝，但必须留下上游原因，供只读核对，不能靠猜测。
    client, store, calls, _, _, control = market_gateway
    control["status"] = 409
    control["body"] = {"code": "concurrent_limit", "message": "account has a pending request"}
    assert post(client, model="enterprise/local-agent").status_code == 502
    assert len(calls) == 1
    call = _first_attempt(store)
    assert call["state"] == "unknown"
    assert call["diagnostic"]["upstream_error"] == (
        '{"code":"concurrent_limit","message":"account has a pending request"}'
    )
    provider.assert_replay_blocked(market_gateway, model="enterprise/local-agent")


def _deadline_binding(monkeypatch, remaining):
    monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", "180")
    return SimpleNamespace(run=SimpleNamespace(metadata={}), metadata={"deadline_at": time.time() + remaining})


def test_model_request_deadline_is_one_clock_for_headers_retries_and_reads(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr("app.infrastructure.xiaox.model_gateway.time.monotonic", lambda: now[0])
    binding = _deadline_binding(monkeypatch, 90)
    deadline = model_request_deadline(binding)
    assert deadline == pytest.approx(1_090.0)
    now[0] = 1_089.0
    assert request_remaining(deadline) == pytest.approx(1.0, abs=1e-3)
    now[0] = 1_090.0
    with pytest.raises(ModelRequestTimeout):
        request_remaining(deadline)


def test_model_request_deadline_requires_a_live_task_deadline(monkeypatch):
    binding = _deadline_binding(monkeypatch, -1)
    with pytest.raises(HTTPException) as caught:
        model_request_deadline(binding)
    assert caught.value.status_code == 408


@pytest.mark.parametrize("raw, seconds", [
    (None, 300), ("240", 240), ("5", 30), ("9999", 600), ("abc", 300),
    ("nan", 300), ("inf", 300), ("-inf", 300), ("30", 30), ("600", 600),
])
def test_model_request_timeout_is_configurable_and_bounded(monkeypatch, raw, seconds):
    if raw is None:
        monkeypatch.delenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", raising=False)
    else:
        monkeypatch.setenv("XCAGI_MODEL_REQUEST_TIMEOUT_SEC", raw)
    assert model_request_timeout_seconds() == seconds


@pytest.mark.parametrize("as_date", [False, True])
def test_provider_retry_after_exceeding_task_budget_is_returned_without_replay(gateway, as_date):
    from email.utils import formatdate

    client, store, calls, _, app = gateway
    hint = formatdate(time.time() + 180, usegmt=True) if as_date else "180"

    provider.mock(app, calls, lambda _: httpx.Response(429, headers={"Retry-After": hint}))
    response = post(client)
    assert response.status_code == 429
    assert 179 <= int(response.headers["retry-after"]) <= 180
    assert len(calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert not store.binding.metadata.get("model_reconciliation_required")


def test_request_trace_and_phase_limits_follow_the_same_run(gateway, monkeypatch):
    client, store, calls, _, _ = gateway
    for phase, seconds in {"connect": 2, "pool": 3, "write": 4, "read": 5}.items():
        monkeypatch.setenv(f"XCAGI_MODEL_{phase.upper()}_TIMEOUT_SEC", str(seconds))
    assert post(client).status_code == 200
    assert calls[0].extensions["timeout"] == {"connect": 2, "pool": 3, "write": 4, "read": 5}
    row = _first_attempt(store)
    assert row["trace_id"] == store.run.to_dict()["trace_id"]
    assert row["provider_response_id"] == "resp_1"
    assert row["response_headers_ms"] <= row["duration_ms"]
    assert row["finished_at"] >= row["started_at"]


@pytest.mark.parametrize(
    "status,slow_phase", [(200, "inference"), (503, "inference"), (200, "response")]
)
def test_real_http_slow_headers_and_body_share_bounded_phase_deadlines(
    gateway, monkeypatch, status, slow_phase
):
    """Use a real loopback socket; byte activity must not refresh the absolute clock."""
    client, store, _, _, app = gateway
    received = []
    stopped = threading.Event()
    expired_budgets = []
    fail_after = anyio.fail_after

    @contextmanager
    def track_expired_budget(delay, **kwargs):
        try:
            with fail_after(delay, **kwargs) as scope:
                yield scope
        except TimeoutError:
            expired_budgets.append(delay)
            raise

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.path)
            self.rfile.read(int(self.headers["content-length"]))
            if slow_phase == "response":
                stopped.wait(1)
            self.send_response(status)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                for _ in range(1000):
                    if stopped.wait(0.02):
                        break
                    self.wfile.write(b" ")

    with provider.loopback(app, store, Handler, stopped):
        monkeypatch.setenv(f"XCAGI_MODEL_{slow_phase.upper()}_TIMEOUT_SEC", "0.1")
        monkeypatch.setattr(anyio, "fail_after", track_expired_budget)
        response = post(client)
        assert response.status_code == 504
        assert len(expired_budgets) == 1
        assert 0 < expired_budgets[0] <= 0.1
        assert received == ["/v1/responses"]
        row = _first_attempt(store)
        assert row["state"] == "unknown"
        assert row["diagnostic"]["request_phase"] == slow_phase
        assert store.binding.metadata["model_reconciliation_required"]
        assert post(client).status_code == 409
        assert received == ["/v1/responses"]


@pytest.fixture
def immediate_model_retry(monkeypatch):
    async def no_wait(*args):
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", no_wait)


def authorize_backup(app, store, *, backup=None, **limits):
    primary = app.state.xiaox_model_route
    backup = backup or replace(
        primary, model="backup-agent", response_model="backup-agent", provider_id="backup", **limits
    )
    app.state.xiaox_model_routes = (primary, backup)
    store.binding.metadata["runtime_config"]["authorized_model_routes"] = [primary.identity, backup.identity]
    return primary, backup


@pytest.mark.parametrize("failure", ["connect", "rate_limit"])
def test_authorized_fallback_preserves_payload_budget_and_sticks_to_effective_route(
    gateway, immediate_model_retry, failure, mocker
):
    client, store, calls, response, app = gateway
    primary, backup = authorize_backup(app, store)
    prepare = mocker.spy(model_gateway, "_prepare_body")
    history = [{"role": "user", "content": "continue original task; do not repeat its completed tool"}]

    def respond(request):
        if calls[-1]["model"] == primary.model:
            if failure == "connect":
                raise httpx.ConnectError("not sent", request=request)
            return httpx.Response(429)
        return httpx.Response(200, json={**response, "model": backup.response_model})

    provider.mock(app, calls, respond, decode=True)
    assert post(client, input=history).status_code == 200
    assert [item["model"] for item in calls] == [primary.model, backup.model]
    assert calls[0]["input"] == history and calls[0]["tools"] == []
    assert calls[1] == {**calls[0], "model": backup.model}
    assert prepare.call_count == 2
    attempts = list(store.binding.metadata["model_requests"].values())
    assert len({item["request_group"] for item in attempts}) == 1
    assert [item["state"] for item in attempts] == ["failed", "completed"]
    assert [item["model"] for item in attempts] == [primary.model, backup.model]
    assert store.run.metadata["runtime_effective_model_route"] == backup.identity
    assert ledger.get_model_wallet("71")["balance_units"] == 98
    # New provider-bound context stays on the selected route on later requests.
    opaque = [{"type": "reasoning", "encrypted_content": "backup-private-state", "summary": []}]
    assert post(client, input=opaque).status_code == 200
    assert [call.args[1] for call in prepare.call_args_list] == [primary, backup] * 2
    assert [item["model"] for item in calls] == [primary.model, backup.model, backup.model]
    assert calls[-1]["input"] == opaque
    assert store.binding.metadata["runtime_config"]["model"] == primary.model


@pytest.mark.parametrize(
    "history",
    [
        [{"id": "provider-saved-item"}],
        [{"type": "reasoning", "summary": []}],
        [{"type": "compaction", "encrypted_content": "state"}],
        [{"type": "message", "role": "user", "content": [{"type": "input_file", "file_id": "f1"}]}],
        [{"type": "message", "role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64,eA=="}]}],
        [{"type": "function_call_output", "call_id": "missing-original-call", "output": "done"}],
    ],
)
def test_nonportable_context_never_crosses_a_model_route(
    gateway, immediate_model_retry, history, tmp_path
):
    client, store, calls, _, app = gateway
    primary, _ = authorize_backup(app, store)
    vision = any(p["type"] == "input_image" for item in history for p in item.get("content", []))
    qualify_gateway_route(app, primary, tmp_path, vision=vision)

    provider.mock(app, calls, lambda _: httpx.Response(429), decode=True)
    assert post(client, input=history).status_code == 429
    assert len(calls) == 3
    assert {item["model"] for item in calls} == {primary.model}
    assert all(item["input"] == history for item in calls)
    assert store.run.metadata["runtime_effective_model_route"] == primary.identity


@pytest.mark.parametrize("failure", ["read_timeout", "server_error", "forbidden"])
def test_authorized_backup_does_not_permit_replaying_an_unknown_or_denied_request(gateway, failure):
    client, store, calls, _, app = gateway
    primary, _ = authorize_backup(app, store)

    provider.mock(app, calls, _failed_reply(failure, "unknown"), decode=True)
    assert post(client).status_code == (403 if failure == "forbidden" else 502)
    assert [item["model"] for item in calls] == [primary.model]


def test_live_candidate_list_cannot_expand_the_tasks_bound_authorization(gateway):
    client, store, calls, _, app = gateway
    authorize_backup(app, store)
    store.binding.metadata["runtime_config"].pop("authorized_model_routes")
    assert post(client).status_code == 409 and not calls


@pytest.mark.parametrize("vendor", ["xiaomi", "local"])
def test_text_budget_keeps_original_opaque_request_separate_from_wire(gateway, vendor, mocker):
    route = replace(gateway[-1].state.xiaox_model_route, upstream_vendor=vendor)
    import xcagi_core

    estimate = mocker.spy(xcagi_core, "context_tokens")
    history = [
        {"type": "reasoning", "encrypted_content": "provider-record"},
        {"type": "compaction", "encrypted_content": "provider-summary"},
        {"role": "user", "content": [{"type": "input_image", "image_url": "image-bytes"}]},
    ]
    body = {"input": history, "prompt": {"variables": {"type": "input_file", "file_data": "file-bytes"}}}
    original = json.dumps(body)
    prepared = model_gateway._prepare_body(body, route)
    assert json.dumps(body) == original and prepared["prompt"] == body["prompt"]
    assert prepared["input"] == (history[2:] if vendor == "xiaomi" else history)
    estimate_text = json.loads(estimate.call_args.args[0])
    assert estimate_text["input"][-1]["content"] == [{"type": "input_image"}]
    assert estimate_text["prompt"]["variables"] == {"type": "input_file"}
    assert all("encrypted_content" not in item for item in estimate_text["input"])
    assert not model_gateway._portable_fallback_body({"input": history})


def test_plain_business_file_identifiers_do_not_block_a_self_contained_tool_history():
    from app.infrastructure.xiaox.model_gateway import _portable_fallback_body

    body = {
        "tools": [{"parameters": {"properties": {"file_id": {"type": "string"}}}}],
        "input": [
            provider.tool_call("c1", "mcp__xcmax__task_evidence", arguments='{"file_id":"business-id"}'),
            {"type": "function_call_output", "call_id": "c1", "output": '{"file_id":"business-id","done":true}'},
        ],
    }
    assert _portable_fallback_body(body)
    call, result = body["input"]
    assert _portable_fallback_body({"input": [result, call]})
    assert not _portable_fallback_body({"input": [{**call, "encrypted_function_args": ["state"]}, result]})
    assert not _portable_fallback_body({"input": [result, {"type": []}]})
    with pytest.raises(TypeError):
        _portable_fallback_body({"input": [{"type": []}]})
    assert not _portable_fallback_body({**body, "prompt": {"id": "provider-template"}})


def test_backup_capacity_does_not_expand_the_original_output_or_call_budget(
    gateway, monkeypatch, immediate_model_retry
):

    client, store, calls, response, app = gateway
    monkeypatch.setenv("XCAGI_XIAOX_MAX_MODEL_CALLS", "2")
    primary, backup = authorize_backup(app, store, max_output_tokens=8000, max_model_calls=100)
    store.binding.metadata["runtime_config"]["max_model_calls"] = 2
    provider.rate_limit(app, calls, {**response, "model": backup.model}, decode=True)
    assert post(client).status_code == 200
    assert [item["max_output_tokens"] for item in calls] == [primary.max_output_tokens] * 2
    assert post(client).status_code == 429
    assert len(calls) == 2


def test_fallback_retry_leaves_verification_inside_original_call_ceiling(
    gateway, monkeypatch, immediate_model_retry
):
    from tests.test_application.test_goal_verification_budget import post_review, reserve, reviewing

    client, store, calls, response, app = gateway
    monkeypatch.setenv("XCAGI_XIAOX_MAX_MODEL_CALLS", "4")
    primary, backup = authorize_backup(app, store, max_model_calls=100)
    metadata = store.binding.metadata
    metadata["runtime_config"]["max_model_calls"] = 4
    metadata["model_requests"] = {
        str(index): {"state": "completed", "purpose": "execution"} for index in range(2)
    }
    reserve(store.run, metadata, calls=4, seconds=60)

    provider.rate_limit(app, calls, response, decode=True)
    refused = post(client)
    assert refused.status_code == 429 and "reserved" in refused.text
    root = metadata["first_failure"]
    assert root["kind"] == "rate_limited" and root["http_status"] == 429
    assert root["attempt"] == 1 and root["outcome"] == "not_started"
    assert store.run.events[-1].data["kind"] == "verification_calls_reserved"
    assert len(calls) == 1 and len(metadata["model_requests"]) == 3
    assert store.run.metadata["runtime_effective_model_route"] == primary.identity
    reviewing(store.run, metadata)
    assert post_review(client).status_code == 200
    assert len(calls) == 2 and len(metadata["model_requests"]) == 4
    receipt = list(metadata["model_requests"].values())[-1]
    assert receipt["purpose"] == "verification" and receipt["state"] == "completed"
    assert receipt["verification_response"] == response
    assert post_review(client).status_code == 429 and len(calls) == 2


def test_verification_fallback_keeps_job_receipt_and_actual_route_observation(
    gateway, immediate_model_retry
):
    from tests.test_application.test_goal_verification_budget import post_review, reserve, reviewing

    client, store, calls, response, app = gateway
    primary, backup = authorize_backup(app, store)
    metadata = store.binding.metadata
    reserve(store.run, metadata, calls=8, seconds=60)
    reviewing(store.run, metadata)

    provider.rate_limit(app, calls, {**response, "model": backup.response_model}, decode=True)
    assert post_review(client).status_code == 200
    attempts = list(metadata["model_requests"].values())
    assert [row["model"] for row in attempts] == [primary.model, backup.model]
    assert [row["state"] for row in attempts] == ["failed", "completed"]
    assert all(row["purpose"] == "verification" for row in attempts)
    assert all(row["verification_job_id"] == "verify-original" for row in attempts)
    assert len({row["request_group"] for row in attempts}) == 1
    assert [row["observation"]["route_identity"] for row in attempts] == [
        primary.identity,
        backup.identity,
    ]
    assert "verification_response" not in attempts[0]
    assert attempts[1]["verification_response"]["model"] == backup.response_model
    assert ledger.get_model_wallet("71")["balance_units"] == 98


def test_effective_route_change_during_backoff_cannot_move_another_requests_context(
    gateway, monkeypatch
):
    client, store, calls, _, app = gateway
    _, backup = authorize_backup(app, store)

    async def concurrent_change(*args):
        store.run.metadata["runtime_effective_model_route"] = backup.identity
        return True

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", concurrent_change)

    provider.mock(app, calls, lambda _: httpx.Response(429))
    assert post(client).status_code == 409
    assert len(calls) == 1


def test_enterprise_limit_is_reserved_before_market_io_and_preserves_wallet(market_gateway):
    from app.infrastructure.billing.tenant_budget import configure_budget, read_budget

    client, _, calls, _, app, control = market_gateway
    ceiling = _deny_below_context_budget(client, calls, app, model="enterprise/local-agent")
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    configure_budget("1", "owner", ceiling, 1)
    control["receipt"] = False
    assert post(client, model="enterprise/local-agent").status_code == 409
    assert len(calls) == 1 and read_budget("1")["reserved_units"] == ceiling
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize(
    "code,expected", [("CODEX_UPSTREAM_REFUSED", 1), ("CODEX_UPSTREAM_PLAN_UNAVAILABLE", 2)]
)
def test_subscription_requires_frozen_backup(market_gateway, immediate_model_retry, code, expected):
    client, store, calls, _, app, _ = market_gateway
    primary, _ = authorize_backup(app, store)

    def respond(request):
        calls.append(json.loads(request.content)["model"])
        return httpx.Response(403, json={"detail": {"code": code, "retry_safe": True}})

    use_model_transport(app, respond)
    assert post(client, model=primary.model).status_code == 403
    assert len(calls) == expected
    assert len(set(calls)) == expected
    assert store.run.metadata["reserved_cost_units"] == 0

    from app.application.task_conversation_store import _turn_progress

    message = _turn_progress({}, store.run, "failed", {})["message"]
    assert ("订阅" in message) == (expected == 2)


@pytest.mark.parametrize("safe,allowed", [(True, True), (False, True), (True, False)])
def test_subscription_switch_settles_only_backup(
    market_gateway, immediate_model_retry, safe, allowed
):
    client, store, calls, _, app, control = market_gateway
    primary = app.state.xiaox_model_route
    backup = replace(primary, model="enterprise/alternate")
    if allowed:
        authorize_backup(app, store, backup=backup)
    control["first_refusal"] = {"code": "CODEX_UPSTREAM_PLAN_UNAVAILABLE", "retry_safe": safe}
    history = [{"role": "user", "content": "continue without repeating the written rows"}]
    received = post(client, model=primary.model, input=history)
    if not safe or not allowed:
        assert received.status_code == 403 and len(calls) == 1
        return
    assert received.status_code == 200, received.text
    first, second = [json.loads(call.content) for call in calls]
    assert first["input"] == history and second == {**first, "model": backup.model}
    assert store.run.metadata["runtime_effective_model_route"] == backup.identity
    assert store.run.metadata["ai_cost_units_total"] == 2
    assert store.run.metadata["reserved_cost_units"] == 0
    assert [call["state"] for call in store.binding.metadata["model_requests"].values()] == [
        "failed",
        "completed",
    ]


@pytest.mark.parametrize("circuit", [True, False])
def test_only_open_route_circuit_can_move_before_local_admission(market_gateway, monkeypatch, circuit):
    from app.domain.model_admission_errors import ModelCircuitOpenError, ModelConcurrencyLimitError
    from app.infrastructure.llm import model_admission

    client, store, calls, _, app, _ = market_gateway
    primary = app.state.xiaox_model_route
    backup = replace(primary, model="enterprise/alternate")
    authorize_backup(app, store, backup=backup)

    @contextmanager
    def slot(target, **kwargs):
        if target.model == primary.model:
            raise (ModelCircuitOpenError if circuit else ModelConcurrencyLimitError)(600)
        yield

    monkeypatch.setattr(model_admission, "model_call_slot", slot)
    result = post(client, model=primary.model)
    if not circuit:
        assert result.status_code == 429 and not calls
        return
    assert result.status_code == 200 and len(calls) == 1
    assert _first_attempt(store)["model"] == backup.model
    assert _first_attempt(store)["attempt"] == 1


@pytest.mark.parametrize("receipt", ["released", "wrong", "unverified", "pending", "timeout", "extra", "quota", "held"])
def test_market_switch_after_live_readback_requires_original_zero_usage(
    market_gateway, immediate_model_retry, monkeypatch, receipt,
):
    client, store, calls, _, app, control = market_gateway
    primary = app.state.xiaox_model_route
    backup = replace(primary, model="enterprise/alternate")
    authorize_backup(app, store, backup=backup)
    control.update(first_status=409, first_refusal={"code": "CODEX_REQUEST_UNRESOLVED", "state": "settling"})
    reads = []

    def read(request):
        key = calls[0].headers["idempotency-key"]
        assert request.method == "GET" and request.url.path == "/api/llm/chat/requests/" + key
        assert request.headers["authorization"] == "Bearer account-secret"
        assert "x-xcmax-route-token" not in request.headers
        reads.append(key)
        if receipt == "timeout":
            raise httpx.ReadTimeout("read")
        payload = {
            "state": "settling" if receipt == "pending" else "failed",
            "client_request_id": "other" if receipt == "wrong" else key,
            "retry_safe": receipt != "unverified",
        }
        if receipt in ("quota", "held"):
            payload = {"state": "completed", "client_request_id": key, "rejection": {
                "code": "CODEX_UPSTREAM_QUOTA_EXHAUSTED", "model": "local-agent", "provider": "enterprise",
                "response_model": primary.response_model, "config_revision": "rev-1", "key_source": "platform",
                "billing_status": "released" if receipt == "quota" else "held",
            }}
        if receipt == "extra":
            payload["response"] = {"id": "partial"}
        return httpx.Response(200, json=payload)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(read), **kw))
    result = post(client, model=primary.model)
    first = _first_attempt(store)
    assert len(reads) == 1 and first["portable_fallback"] is True
    assert store.binding.metadata["first_failure"]["http_status"] == 409
    if receipt not in ("released", "quota"):
        assert len(calls) == 1 and result.status_code == 502
        assert first["state"] == "unknown" and store.binding.metadata["model_reconciliation_required"]
        return
    assert result.status_code == 200 and len(calls) == 2
    assert first["state"] == "failed" and first["usage"]["total_tokens"] == 0
    if receipt == "released":
        assert first["reconciled_rejection"]["client_request_id"] == reads[0]
    else:
        assert first["reconciled_rejection"]["billing_status"] == "released"
    assert store.run.metadata["runtime_effective_model_route"] == backup.identity
    assert store.run.metadata["ai_cost_units_total"] == 2 and not store.run.metadata["reserved_cost_units"]


@pytest.mark.parametrize("scope", ["model", "account"])
def test_only_pre_dispatch_model_cooldown_can_move_before_retry_after(market_gateway, immediate_model_retry, scope):
    client, store, calls, _, app, control = market_gateway
    primary = app.state.xiaox_model_route
    authorize_backup(app, store, backup=replace(primary, model="enterprise/alternate"))
    control.update(first_status=429, first_headers={"retry-after": "7200"}, first_refusal={
        "code": "MODEL_CONCURRENCY_SATURATED", "scope": scope, "reason": "quota_cooldown", "dispatched": False,
    })
    result = post(client, model=primary.model)
    assert (result.status_code, len(calls)) == ((200, 2) if scope == "model" else (429, 1))


def _market_frames(payload, text):
    created = {"id": payload["id"], "model": payload["model"], "status": "in_progress", "output": []}
    return [
        {"type": "response.created", "response": created},
        {"type": "response.output_text.delta", "delta": text, "response": None},
        {"type": "response.completed", "response": payload},
    ]


@pytest.mark.parametrize("tool_frame, receipt", [(False, True), (True, True), (True, False)])
def test_market_nullable_frames_wait_for_terminal_receipt(market_gateway, tool_frame, receipt):
    from app.application.agent_orchestrator.trace_payloads import runtime_model_observation

    client, store, calls, response, _, control = market_gateway
    control["receipt"] = receipt
    if tool_frame:
        tool = provider.tool_call("nullable-tool", "update_plan", id="fc")
        response["output"] = [tool, {"type": "message", "id": "msg"}]

    def frames(payload):
        events = _market_frames(payload, "held" if tool_frame else "fixture")
        if tool_frame:
            events[1]["output_index"] = 1
            events.insert(1, {"type": "response.output_item.added", "output_index": 0, "item": tool, "response": None})
        return events

    control["stream_frames"] = frames
    received = post(client, model="enterprise/local-agent", stream=True)
    assert len(calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert len(ledger.list_model_usage_entries(run_id=store.run.run_id)) == int(receipt)
    row = _first_attempt(store)
    if tool_frame:
        assert ("nullable-tool" in received.text) is receipt
        assert row["state"] == ("completed" if receipt else "unknown")
        return
    assert received.status_code == 200
    trace = runtime_model_observation(store.run)["llm_trace"]
    assert row["state"] == "completed", (
        row["state"], row.get("model_identity_verified"), row.get("usage"),
        row.get("diagnostic", {}).get("failure_kind"), trace["status"],
    )
    assert trace["model_identity_verified"] is True
    assert trace["total_tokens"] == 2000
    assert row["usage"]["total_tokens"] == 2000
    assert "response.completed" in received.text and "model_identity_missing" not in received.text


@pytest.mark.parametrize("invalid", ["unbound_delta", "created_null", "terminal_null", "malformed_delta", "wrong_identity"])
def test_market_null_identity_frames_remain_fail_closed(market_gateway, invalid):
    client, store, calls, _, _, control = market_gateway

    def frames(payload):
        created, delta, terminal = _market_frames(payload, "must-not-escape")
        if invalid == "unbound_delta":
            return [delta, created, terminal]
        if invalid == "created_null":
            created["response"] = None
        elif invalid == "terminal_null":
            terminal["response"] = None
        elif invalid == "malformed_delta":
            delta["response"] = "malformed"
        elif invalid == "wrong_identity":
            delta["response"] = {"id": payload["id"], "model": "wrong-model"}
        return [created, delta, terminal]

    control["stream_frames"] = frames
    received = post(client, model="enterprise/local-agent", stream=True)
    assert received.status_code == 200
    assert _first_attempt(store)["state"] == "unknown"
    assert _first_attempt(store).get("usage") is None
    assert store.binding.metadata["model_reconciliation_required"] is True
    assert len(calls) == 1 and not ledger.list_model_usage_entries(run_id=store.run.run_id)
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert "response.completed" not in received.text
    assert post(client, model="enterprise/local-agent").status_code == 409
    assert len(calls) == 1


@pytest.mark.parametrize("response_id", ["x" * 429, "x" * 1025, "bad\nid", " "], ids=["opaque429", "overlimit", "control", "blank"])
def test_market_provider_response_id_bound_without_weakening_identity(market_gateway, response_id):
    client, store, calls, response, _, _ = market_gateway
    response["id"] = response_id
    result = post(client, model="enterprise/local-agent", stream=True)
    assert result.status_code == 200
    row = _first_attempt(store)
    if len(response_id) == 429:
        assert row["provider_response_id"] == response_id
        assert row["state"] == "completed"
        assert row["model_identity_verified"] is True
        assert row["usage"]["total_tokens"] == 2000
    else:
        assert row["state"] == "unknown"
        assert row.get("usage") is None
        assert row["diagnostic"]["failure_kind"] == "model_identity_missing"
    assert len(calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize("tool_failed", [True, False])
def test_exhausted_execution_calls_keep_reserved_review_and_cannot_replay(gateway, tool_failed):
    from app.application.agent_runtime.verification_budget import execution_headroom
    from tests.test_application.test_goal_verification_budget import reserve

    client, store, calls, _, _ = gateway
    meta = store.binding.metadata
    meta["runtime_config"]["max_model_calls"] = 12
    meta["model_requests"] = {str(i): {"state": "completed", "purpose": "execution"} for i in range(10)}
    reserve(store.run, meta, calls=12)
    original = {"stage": "tool", "kind": "tool_blocked", "call_id": "a0", "retryable": False}
    if tool_failed:
        meta["first_failure"] = original.copy()
    assert execution_headroom(meta) == {"execution_calls_left": 1, "verification_calls_reserved": 1}
    assert post(client).status_code == 200
    assert execution_headroom(meta) == {"execution_calls_left": 0, "verification_calls_reserved": 1}
    assert post(client).status_code == 429 and len(calls) == 1
    if tool_failed:
        assert meta["first_failure"] == original
        assert store.run.events[-1].data["kind"] == "verification_calls_reserved"
    else:
        assert meta["first_failure"]["kind"] == "verification_calls_reserved"
        assert meta["first_failure"]["outcome"] == "not_started"
    assert not meta.get("model_reconciliation_required")
