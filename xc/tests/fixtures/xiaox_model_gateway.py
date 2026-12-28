"""Original HTTP model gateway with controlled provider and real local wallet."""


import json
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import anyio
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator.run_models import AgentRun
from app.infrastructure.billing import model_usage as ledger
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.model_gateway import MODEL_PATH, router
from app.infrastructure.xiaox.policy import ModelRoute
from tests.fixtures.xiaox_http_runtime import use_model_transport


class Store:
    def __init__(self, route):
        self.run = AgentRun(user_id="71", message="test")
        self.run.metadata["runtime_context"] = {"actor_id": "71", "tenant_id": "1"}
        self.run.metadata["xiaox_runtime"] = {
            "runtime_config": route.runtime_identity(),
            "deadline_at": time.time() + 60,
        }
        self.binding = SimpleNamespace(
            run=self.run,
            run_id=self.run.run_id,
            context=self.run.metadata["runtime_context"],
            metadata=self.run.metadata["xiaox_runtime"],
        )
        self.route_max_model_calls = route.max_model_calls

    def get(self, run_id):
        assert run_id == self.run.run_id
        return self.binding

    def revoke_when(self, condition, reason):
        authenticate = self.authenticate

        def check_authority(token, audience="mcp"):
            if condition():
                raise XiaoxBindingError("cancelled", reason)
            return authenticate(token, audience)

        self.authenticate = check_authority

    def authenticate(self, token, audience="mcp"):
        if token != "model-secret" or audience != "model":
            raise XiaoxBindingError("token_invalid", "wrong audience")
        return self.binding

    @contextmanager
    def scope(self, token, audience="mcp"):
        from app.infrastructure.llm.model_admission import model_rate_limit_scope

        with model_rate_limit_scope(self.binding.context):
            yield self.authenticate(token, audience)

    def update(self, run_id, mutation, **kwargs):
        assert run_id == self.run.run_id
        mutation(self.run, self.binding.metadata)
        return self.binding


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    from app.infrastructure.llm import model_admission

    # Every fixture is a fresh host/account. Faults in one independent request
    # scenario must not leave the next scenario's process-local circuit open.
    monkeypatch.setattr(model_admission, "_MODEL_BREAKERS", {})
    monkeypatch.setattr(model_admission, "_MODEL_INFLIGHT", 0)
    monkeypatch.setattr(model_admission, "_MODEL_ROUTE_INFLIGHT", {})
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    monkeypatch.setenv("MODEL_USAGE_WALLET_REQUIRED", "1")
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.admit_model_call", lambda *a, **k: None
    )
    ledger.set_model_wallet_balance("71", 100)
    route = ModelRoute(
        base_url="http://127.0.0.1:9876/v1",
        model="local-agent",
        provider_id="enterprise",
        upstream_vendor="local",
        context_window=32000,
        max_output_tokens=4000,
    )
    store, calls = Store(route), []
    response = {
        "id": "resp_1",
        "model": route.response_model,
        "status": "completed",
        "output": [],
        "usage": {"input_tokens": 1500, "output_tokens": 500, "total_tokens": 2000},
    }

    def handler(request):
        # Cost must be reserved atomically before a request reaches the model.
        assert ledger.get_model_wallet("71")["balance_units"] == 68
        calls.append(request)
        return reply(b'"stream":true' in request.content, response)

    app = FastAPI()
    app.state.xiaox_binding_store = store
    app.state.xiaox_model_route = route
    app.state.xiaox_run_id = store.run.run_id
    use_model_transport(app, handler)
    app.include_router(router)
    with TestClient(app) as client:
        yield client, store, calls, response, app


def post(client, *, auth_token="model-secret", **body):
    return client.post(
        MODEL_PATH,
        headers={"authorization": f"Bearer {auth_token}"},
        json={"model": "local-agent", "input": "test", **body},
    )


def tool_call(call_id, name="mcp__xcmax__execute_action", **extra):
    return {"type": "function_call", "name": name, "call_id": call_id, "arguments": "{}", **extra}


def frame(event):
    return f"data: {json.dumps(event)}\n\n".encode()


def sse(events, headers=()):
    headers = [*headers, ("content-type", "text/event-stream")]
    return httpx.Response(200, headers=headers, content=b"".join(map(frame, events)))


def reply(stream, response, headers=()):
    if stream:
        return sse([{"type": "response.completed", "response": response}], headers)
    return httpx.Response(200, headers=headers, json=response)


def set_route(app, store, **changes):
    route = replace(app.state.xiaox_model_route, **changes)
    app.state.xiaox_model_route = route
    store.binding.metadata["runtime_config"] = route.runtime_identity()
    return route


def mock(app, calls, reply, *, decode=False, client=None):
    """Record each physical request, including attempts that raise before a response."""

    def handle(request):
        calls.append(json.loads(request.content) if decode else request)
        return reply(request)

    if client is None:
        use_model_transport(app, handle)
    else:
        app.state.xiaox_http_client_factory = lambda **kw: client(
            transport=httpx.MockTransport(handle), **kw
        )


def rate_limit(app, calls, response, *, refusals=1, decode=False, retry_after=None):
    def respond(request):
        if len(calls) <= refusals:
            headers = {"retry-after": retry_after} if retry_after else {}
            return httpx.Response(429, headers=headers)
        return httpx.Response(200, json=response)

    mock(app, calls, respond, decode=decode)


def assert_replay_blocked(gateway, **body):
    client, store, calls, *_ = gateway
    assert store.binding.metadata["model_reconciliation_required"] is True
    assert post(client, **body).status_code == 409
    assert len(calls) == 1


async def cancel_after_dispatch(app, calls, timeout, *, client=None):
    """Cancel the original ASGI request only after its provider has begun waiting."""
    started = anyio.Event()
    cancellations = []

    async def pending(request):
        started.set()
        await anyio.sleep_forever()

    mock(app, calls, pending, client=client)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://runtime.test"
    ) as http:

        async def send():
            with anyio.CancelScope() as cancellation:
                cancellations.append(cancellation)
                await post(http)

        async with anyio.create_task_group() as requests:
            requests.start_soon(send)
            with anyio.fail_after(timeout):
                await started.wait()
            cancellations[0].cancel()
    return cancellations


@contextmanager
def loopback(app, store, handler, stopped=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
        )
        worker.start()
        try:
            set_route(app, store, base_url=f"http://127.0.0.1:{server.server_port}/v1")
            app.state.xiaox_http_client_factory = httpx.AsyncClient
            yield
        finally:
            if stopped is not None:
                stopped.set()
            server.shutdown()
            worker.join(timeout=2)
