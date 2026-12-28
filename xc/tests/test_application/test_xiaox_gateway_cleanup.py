"""A broken receipt store or transport must not consume future model capacity."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace

import anyio
import httpx
import pytest
from starlette.requests import ClientDisconnect, Request

from app.infrastructure.billing import model_usage as ledger
from app.infrastructure.llm import model_admission
from app.infrastructure.xiaox.model_gateway import (
    MODEL_PATH,
    _finish,
    forward_responses,
    response_usage,
)
from tests.fixtures import xiaox_model_gateway as upstream
from tests.fixtures.xiaox_model_gateway import gateway as gateway
from tests.fixtures.xiaox_model_gateway import post


def _created():
    return upstream.frame({
        "type": "response.created",
        "response": {"model": "local-agent", "status": "in_progress"},
    })


def _respond_with_stream(app, calls, client, stream):
    def respond(_request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream())

    upstream.mock(app, calls, respond, client=client)


def _fail_store_after_dispatch(store, calls, failure, monkeypatch):
    original_update = store.update

    def update(*args, **kwargs):
        if calls and failure == "storage":
            raise OSError("injected receipt store outage")
        return original_update(*args, **kwargs)

    monkeypatch.setattr(store, "update", update)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["storage", "response", "client"])
def test_failed_model_cleanup_releases_actual_capacity(gateway, monkeypatch, stream, failure):
    client, store, calls, _, app = gateway
    closed = []
    _fail_store_after_dispatch(store, calls, failure, monkeypatch)

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if stream:
                yield _created()
            raise httpx.ReadError("injected provider disconnect")

        async def aclose(self):
            closed.append("response")
            if failure == "response":
                raise OSError("injected response close failure")

    class TrackedClient(httpx.AsyncClient):
        async def aclose(self):
            closed.append("client")
            await super().aclose()
            if failure == "client":
                raise OSError("injected client close failure")

    _respond_with_stream(app, calls, TrackedClient, BrokenStream)
    with pytest.raises(OSError):
        post(client, stream=stream)

    assert closed == ["response", "client"]
    assert model_admission._MODEL_INFLIGHT == 0
    assert len(calls) == 1
    call = next(iter(store.binding.metadata["model_requests"].values()))
    assert call["state"] == ("reserved" if failure == "storage" else "unknown")
    assert store.run.metadata["reserved_cost_units"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "storage", "client"])
async def test_request_cancellation_keeps_unknown_usage_and_releases_capacity(
    gateway, monkeypatch, failure
):
    _, store, calls, _, app = gateway
    closed = []
    _fail_store_after_dispatch(store, calls, failure, monkeypatch)

    class TrackedClient(httpx.AsyncClient):
        async def aclose(self):
            await anyio.sleep(0)
            await super().aclose()
            closed.append("client")
            if failure == "client":
                raise OSError("injected client close failure")

    cancellations = await upstream.cancel_after_dispatch(app, calls, 10, client=TrackedClient)
    assert cancellations[0].cancelled_caught
    assert len(calls) == 1
    assert closed == ["client"]
    assert model_admission._MODEL_INFLIGHT == 0
    call = next(iter(store.binding.metadata["model_requests"].values()))
    assert call["state"] == ("reserved" if failure == "storage" else "unknown")
    if failure != "storage":
        assert store.binding.metadata["model_reconciliation_required"] is True
    assert store.run.metadata["reserved_cost_units"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("failure_at", ["header", "body"])
async def test_stream_send_failure_closes_iterator_and_transports(
    gateway, monkeypatch, cancelled, failure_at
):
    _, store, calls, _, app = gateway
    closed, iterated = [], []

    class PendingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            iterated.append(True)
            yield _created()

        async def aclose(self):
            closed.append("response")

    class TrackedClient(httpx.AsyncClient):
        async def aclose(self):
            await super().aclose()
            closed.append("client")

    _respond_with_stream(app, calls, TrackedClient, PendingStream)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": MODEL_PATH,
        "raw_path": MODEL_PATH.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", b"Bearer model-secret"),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("runtime.test", 80),
    }

    async def receive():
        return {
            "type": "http.request",
            "body": json.dumps({"model": "local-agent", "input": "test", "stream": True}).encode(),
            "more_body": False,
        }

    async def send(message):
        target = "http.response.start" if failure_at == "header" else "http.response.body"
        if message["type"] != target:
            return
        if cancelled:
            raise asyncio.CancelledError
        raise OSError("client disconnected during response send")

    response = await forward_responses(Request({**scope, "app": app}, receive))
    with pytest.raises(asyncio.CancelledError if cancelled else ClientDisconnect):
        await response(scope, receive, send)

    assert iterated == ([True] if failure_at == "body" else [])
    assert response.body_iterator.ag_frame is None
    assert closed == ["response", "client"]
    assert model_admission._MODEL_INFLIGHT == 0
    assert len(calls) == 1
    call = next(iter(store.binding.metadata["model_requests"].values()))
    assert call["state"] == "unknown"
    assert store.binding.metadata["model_reconciliation_required"] is True
    assert store.run.metadata["reserved_cost_units"] > 0


@pytest.mark.parametrize("other_state", [None, "reserved", "unknown"])
def test_original_late_usage_receipt_clears_only_resolved_model_hold(gateway, other_state):
    client, store, calls, response, app = gateway
    usage = response.pop("usage")
    assert post(client).status_code == 502
    request_id, original = next(iter(store.binding.metadata["model_requests"].items()))
    assert original["state"] == "unknown"
    if other_state is not None:
        store.binding.metadata["model_requests"]["other-original-request"] = {"state": other_state}
    known = response_usage({"usage": usage})
    for _ in range(2):
        _finish(store, store.run.run_id, request_id, usage=known, usage_key=original["usage_key"])
    assert store.binding.metadata.get("model_reconciliation_required", False) is (
        other_state is not None
    )
    assert len(calls) == len(store.run.llm_calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 98
    assert store.run.metadata["ai_cost_units_total"] == 2
    if other_state is None:
        from app.infrastructure.xiaox.model_gateway import _claim

        _claim(store, "model-secret", app.state.xiaox_model_route, "next-authorized-request")
    else:
        assert post(client).status_code == 409


def test_stalled_transport_close_has_a_bounded_grace_and_releases_capacity(gateway, monkeypatch):
    client, store, calls, _, app = gateway
    monkeypatch.setenv("XCAGI_MODEL_RESPONSE_TIMEOUT_SEC", "0.1")
    monkeypatch.setenv("XCAGI_MODEL_CLEANUP_TIMEOUT_SEC", "0.1")
    closed = []

    class StalledClient(httpx.AsyncClient):
        async def aclose(self):
            try:
                await anyio.sleep_forever()
            finally:
                closed.append(True)
                await super().aclose()

    async def stalled(request):
        await anyio.sleep_forever()

    upstream.mock(app, calls, stalled, client=StalledClient)
    started = time.monotonic()
    assert post(client).status_code == 504
    assert time.monotonic() - started < 1
    assert closed == [True] and len(calls) == 1
    assert model_admission._MODEL_INFLIGHT == 0
    assert store.binding.metadata["model_reconciliation_required"]


def test_repeated_settlement_projection_failure_preserves_original_safe_refusal(
    gateway, monkeypatch
):
    client, store, calls, _, _ = gateway
    update = store.update

    def unavailable(run_id, mutation, **kwargs):
        if mutation.__name__ == "finish":
            raise sqlite3.OperationalError("secret SQL parameters")
        return update(run_id, mutation, **kwargs)

    monkeypatch.setattr(store, "update", unavailable)
    response = post(client)
    assert response.status_code == 503
    assert "secret SQL" not in response.text
    assert len(calls) == 1 and model_admission._MODEL_INFLIGHT == 0
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["state"] == "reserved"
    assert row["diagnostic"]["failure_kind"] == "model_settlement_storage_failed"
    assert post(client).status_code == 409 and len(calls) == 1


@pytest.mark.parametrize("failure", ["connect", "rate_limit"])
def test_backoff_disconnect_cannot_clear_an_existing_model_failure(gateway, monkeypatch, failure):
    from app.infrastructure.xiaox import model_gateway

    client, store, calls, _, app = gateway
    monkeypatch.setenv("XCAGI_MODEL_BREAKER_THRESHOLD", "2")
    route = app.state.xiaox_model_route
    provider = SimpleNamespace(
        provider_id=route.provider_id, model=route.model, route_identity=route.identity
    )
    with model_admission.model_rate_limit_scope(store.binding.context), pytest.raises(TimeoutError):
        with model_admission.model_call_slot(provider):
            raise TimeoutError("prior provider failure")

    def fail(request):
        if failure == "connect":
            raise httpx.ConnectError("not sent", request=request)
        return httpx.Response(429)

    async def disconnected(*args):
        return False

    monkeypatch.setattr(model_gateway, "_wait_for_model_retry", disconnected)
    upstream.mock(app, calls, fail)
    assert post(client).status_code == 499
    with (
        model_admission.model_rate_limit_scope(store.binding.context),
        pytest.raises(model_admission.ModelCircuitOpenError),
    ):
        with model_admission.model_call_slot(provider):
            pytest.fail("Disconnect is not evidence that the failed provider recovered")
    assert len(calls) == 1 and model_admission._MODEL_INFLIGHT == 0
