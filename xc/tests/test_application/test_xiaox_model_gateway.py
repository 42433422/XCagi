"""Admission/settlement failures must stop provider I/O and future tool work."""

import json
import sqlite3
import time
from contextlib import closing, contextmanager

import httpx
import pytest
from fastapi import Request
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError
from xcagi_core import claim_model_tool

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.infrastructure.billing import model_usage as ledger
from app.infrastructure.billing.model_reservation import (
    ModelReservationError,
    reserve_model_usage,
    settle_model_usage,
)
from app.infrastructure.xiaox.model_gateway import (
    MODEL_PATH,
    _finish,
    _wait_for_model_retry,
    response_usage,
)
from tests.fixtures import xiaox_model_gateway as provider
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import qualify_gateway_route, use_model_transport
from tests.fixtures.xiaox_model_gateway import gateway as gateway
from tests.fixtures.xiaox_model_gateway import post as post


def test_stream_byte_limit_counts_original_proposals_and_terminal_together():
    from xcagi_core import EventSequence

    from app.infrastructure.xiaox.model_tool_contract import ModelGatewayContractError

    for limit in (5, 6):
        stream = EventSequence("openai")
        assert stream.stage("response.function_call_arguments.delta", False, "{}") is None
        assert stream.forward(b"abc", None, limit, ModelGatewayContractError) == ([], [])
        stream.verify_tools({}, lambda frames, response: frames)
        if limit == 5:
            with pytest.raises(ModelGatewayContractError) as error:
                stream.forward(b"end", True, limit, ModelGatewayContractError)
            assert error.value.code == "model_tool_stream_too_large"
        else:
            assert stream.forward(b"end", True, limit, ModelGatewayContractError) == ([b"abc", b"end"], [])


def test_progress_excludes_tool_input_and_unknown_deltas(gateway):
    client, store, _, response, app = gateway
    frames = [
        {"type": "response.created", "response": {**response, "status": "in_progress"}},
        {"type": "response.unknown.delta", "delta": "其他内容"},
        {"type": "response.reasoning_text.delta", "delta": "原始数据"},
        {"type": "response.reasoning_summary_text.delta", "summary_index": 0, "delta": "摘要"},
        {"type": "response.output_text.delta", "delta": "答复"},
        {"type": "response.completed", "response": response},
    ]
    use_model_transport(app, lambda _: provider.sse(frames))
    assert '"type": "response.completed"' in post(client, stream=True).text
    progress = [e.data for e in store.run.events if e.event_type == "runtime.model.delta"]
    assert "".join(d.get("reply", "") for d in progress) == "答复"
    assert "".join(d.get("reasoning", "") for d in progress) == "摘要"


@pytest.mark.parametrize("case", ["custom", "mismatch", "conflict", "wrong_id", "valid"])
def test_held_progress_shares_the_tool_release_boundary(gateway, case):
    client, store, _, response, app = gateway
    tool = provider.tool_call("c", "update_plan", id="fc")
    response["output"] = [tool, {"type": "message", "id": "msg"}]
    if case == "mismatch":
        response["model"] = "fallback"
    frames = [
        {"type": "response.created", "response": {"id": response["id"], "model": "local-agent"}},
        {"type": "response.output_item.added", "output_index": 0, "item": tool},
        {"type": "response.output_text.delta", "output_index": int(case != "conflict"), "delta": "held-text"},
        {"type": "response.completed", "response": response},
    ]
    if case == "custom":
        frames[1] = {"type": "response.custom_tool_call_input.delta", "delta": "unsupported-input"}
    if case == "wrong_id":
        frames[2]["item_id"] = "fc"
    use_model_transport(app, lambda _: provider.sse(frames))
    output = post(client, stream=True).text
    assert "unsupported-input" not in output
    assert ("held-text" in output) == (case == "valid")
    replies = [e.data.get("reply") for e in store.run.events if e.event_type == "runtime.model.delta"]
    assert replies == (["held-text"] if case == "valid" else [])


@pytest.mark.parametrize("stream", [False, True])
def test_wallet_reserved_before_io_and_actual_usage_settles_once(gateway, stream):
    client, store, calls, _, _ = gateway
    store.binding.context["employee_id"] = "procurement"
    store.run.metadata["task_context"] = {"task_id": "purchase-order"}
    response = post(client, stream=stream)
    assert response.status_code == 200
    assert len(calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 98
    assert store.run.llm_calls[0].total_tokens == 2000
    row = next(iter(store.binding.metadata["model_requests"].values()))
    settle_model_usage(row["usage_key"], row["usage"])
    assert ledger.get_model_wallet("71")["balance_units"] == 98
    [entry] = ledger.list_model_usage_entries(run_id=store.run.run_id)
    assert entry["cost_units"] == 2
    assert entry["metadata"]["usage_scope"] == {
        "tenant_id": "1", "employee_id": "procurement", "task_id": "purchase-order"
    }


def test_event_budget_caps_wire_output_and_rejects_an_oversized_followup(gateway):
    client, store, calls, _, _ = gateway
    store.binding.context["_employee_event_binding"] = {"max_patch_budget_tokens": 4000}
    assert post(client).status_code == 200
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["patch_token_reservation"] == 4000
    assert 0 < json.loads(calls[0].content)["max_output_tokens"] < 4000
    assert post(client, input="x" * 2100).status_code == 402
    assert len(calls) == 1


def test_missing_or_wrong_audience_never_contacts_provider(gateway):
    client, _, calls, _, _ = gateway
    assert client.post(MODEL_PATH, json={}).status_code == 401
    assert (
        client.post(MODEL_PATH, headers={"authorization": "Bearer mcp-secret"}, json={}).status_code
        == 403
    )
    assert not calls


@pytest.mark.parametrize(
    "body",
    [
        {"model": "gpt-fallback"},
        {"max_output_tokens": 4001},
        {"tools": [{"type": "web_search"}]},
        {"tools": [{"type": "function", "name": "shell"}]},
        {"previous_response_id": "another-tenants-response"},
        {"allow_failover": True},
        {"disable_fallbacks": False},
        {"num_retries": 5},
        {"extra_body": {"disable_fallbacks": False}},
        {"provider": {"order": ["another-provider"]}},
    ],
)
def test_route_and_tools_cannot_be_changed_by_model(gateway, body):
    client, _, calls, _, _ = gateway
    assert post(client, **body).status_code in {400, 403, 409}
    assert not calls
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize(
    "budget",
    [
        {"ai_cost_budget_units": 1},
        {"ai_cost_budget_units": 100, "ai_cost_units_total": "unknown"},
        {"ai_cost_budget_units": 1, "reserved_cost_units": -31},
        {"ai_cost_budget_units": 100, "reserved_cost_units": False},
        {"ai_cost_budget_units": 100, "reserved_cost_units": 1.5},
    ],
)
def test_budget_denies_before_network_or_wallet_debit(gateway, budget):
    client, store, calls, _, _ = gateway
    store.run.metadata.update(budget)
    assert post(client).status_code == 402
    assert not calls
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert not store.binding.metadata.get("model_requests")
    assert all(store.run.metadata[key] is value for key, value in budget.items())


def test_insufficient_wallet_does_not_call_model(gateway):
    client, _, calls, _, _ = gateway
    ledger.set_model_wallet_balance("71", 1)
    assert post(client).status_code == 402
    assert not calls
    assert ledger.get_model_wallet("71")["balance_units"] == 1


def test_missing_usage_is_unknown_and_blocks_next_call(gateway):
    client, store, calls, response, _ = gateway
    response.pop("usage")
    assert post(client).status_code == 502
    provider.assert_replay_blocked(gateway)
    assert ledger.get_model_wallet("71")["balance_units"] == 68


def test_usage_event_replay_does_not_double_count(gateway):
    client, store, _, _, _ = gateway
    assert post(client).status_code == 200
    key, row = next(iter(store.binding.metadata["model_requests"].items()))
    _finish(store, store.run.run_id, key, usage=row["usage"], usage_key=row["usage_key"])
    assert len(store.run.llm_calls) == 1
    assert store.run.metadata["ai_cost_units_total"] == 2


def test_redirect_never_follows_or_leaks_gateway_token(gateway):
    client, store, _, _, app = gateway
    seen = []

    def redirect(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://api.openai.com/v1/responses"})

    use_model_transport(app, redirect)
    assert post(client).status_code == 502
    assert seen == ["http://127.0.0.1:9876/v1/responses"]
    assert store.binding.metadata["model_reconciliation_required"]


def test_model_call_budget_refusal_is_committed_as_a_readable_stop_reason(gateway, monkeypatch):
    client, store, calls, _, _ = gateway
    # 宿主默认不再按平台的准入值限制轮次，这里显式收紧上限以验证停止原因仍可读。
    monkeypatch.setenv("XCAGI_XIAOX_MAX_MODEL_CALLS", str(store.route_max_model_calls))
    store.binding.metadata["model_requests"] = {
        f"call-{index}": {"state": "completed"} for index in range(store.route_max_model_calls)
    }
    assert post(client).status_code == 429
    assert not calls
    limit = store.binding.metadata.get("model_call_limit")
    assert limit and limit["reason"] == "model_call_budget_exhausted"
    assert limit["max_model_calls"] == store.route_max_model_calls


@pytest.mark.parametrize(
    ("header", "connected", "delay_bounds", "status"),
    [
        ("12", True, [(12.0, 12.0)], 200),
        ("120", True, [], 429),
        ("12", False, [(12.0, 12.0)], 499),
        (None, True, [(0.25, 0.5), (0.5, 0.75)], 200),
    ],
)
def test_rate_limited_model_retries_respect_budget_disconnect_and_billing(
    gateway, monkeypatch, header, connected, delay_bounds, status
):
    client, store, calls, response, app = gateway
    sleeps = []

    async def wait_for_retry(request, delay):
        sleeps.append(delay)
        return connected

    monkeypatch.setattr(
        "app.infrastructure.xiaox.model_gateway._wait_for_model_retry", wait_for_retry
    )

    provider.rate_limit(app, calls, response, refusals=1 if header else 2, retry_after=header)
    result = post(client)
    assert result.status_code == status
    # Exercise the shared Tenacity policy: bounded jitter may vary, while the
    # provider's Retry-After lower bound and the three-attempt cap cannot.
    assert len(sleeps) == len(delay_bounds)
    for actual, (minimum, maximum) in zip(sleeps, delay_bounds, strict=True):
        assert minimum <= actual <= maximum
    assert len(calls) == len(delay_bounds) + int(connected)
    assert len(calls) <= 3
    assert ledger.get_model_wallet("71")["balance_units"] == (98 if status == 200 else 100)
    rows = list(store.binding.metadata["model_requests"].values())
    assert rows[0]["state"] == "failed" and rows[0]["cost_units"] == 0
    assert not store.binding.metadata.get("model_reconciliation_required")
    if status == 429:
        assert result.headers["Retry-After"] == header


@pytest.mark.parametrize("kind", ["concurrency", "circuit", "rate"])
@pytest.mark.parametrize(
    ("mode", "expected", "expected_admissions", "expected_waits"),
    [
        ("recover", 200, 2, 1),
        ("exhaust", 429, 3, 2),
        ("deadline", 429, 1, 0),
        ("disconnect", 499, 1, 1),
    ],
)
def test_local_model_admission_retry_never_reserves_or_dispatches_while_waiting(
    gateway, monkeypatch, kind, mode, expected, expected_admissions, expected_waits
):
    from app.domain.model_admission_errors import (
        ModelCircuitOpenError,
        ModelConcurrencyLimitError,
        ModelRateLimitError,
    )
    from app.infrastructure.llm import model_admission

    client, store, calls, _, _ = gateway
    attempts, waits = [], []
    active = 0
    error_type = {
        "concurrency": ModelConcurrencyLimitError,
        "circuit": ModelCircuitOpenError,
        "rate": ModelRateLimitError,
    }[kind]
    original_deadline = store.binding.metadata["deadline_at"]
    retry_after = 120 if mode == "deadline" else 1

    def check():
        attempts.append(kind)
        if mode != "recover" or len(attempts) == 1:
            raise error_type(retry_after)

    @contextmanager
    def slot(*args, **kwargs):
        nonlocal active
        if kind != "rate":
            check()
        active += 1
        try:
            yield
        finally:
            active -= 1

    def admit(*args, **kwargs):
        if kind == "rate":
            check()

    async def wait(request, delay):
        waits.append(delay)
        assert active == 0
        assert not calls
        assert not store.binding.metadata.get("model_requests")
        assert ledger.get_model_wallet("71")["balance_units"] == 100
        return mode != "disconnect"

    monkeypatch.setattr(model_admission, "model_call_slot", slot)
    monkeypatch.setattr(model_admission, "admit_model_call", admit)
    monkeypatch.setattr(
        "app.infrastructure.xiaox.model_gateway._wait_for_model_retry", wait
    )
    result = post(client)
    assert result.status_code == expected
    assert len(attempts) == expected_admissions
    assert waits == [1.0] * expected_waits
    assert active == 0
    assert store.binding.metadata["deadline_at"] == original_deadline
    assert not store.binding.metadata.get("model_reconciliation_required")
    rows = list(store.binding.metadata.get("model_requests", {}).values())
    if expected == 200:
        assert len(calls) == len(rows) == 1
        assert rows[0]["attempt"] == 1 and rows[0]["state"] == "completed"
        assert ledger.get_model_wallet("71")["balance_units"] == 98
    else:
        assert not calls and not rows
        assert ledger.get_model_wallet("71")["balance_units"] == 100
        if expected == 429:
            assert result.headers["Retry-After"] == str(retry_after)


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [12, 60])
async def test_rate_limit_wait_stops_when_asgi_client_disconnects(delay):
    async def receive():
        return {"type": "http.disconnect"}

    request = Request({"type": "http"}, receive=receive)
    started = time.monotonic()
    assert not await _wait_for_model_retry(request, delay)
    assert time.monotonic() - started < 0.1


def test_unknown_usage_is_not_zero():
    assert response_usage({}) is None
    assert response_usage({"usage": {"input_tokens": -1, "output_tokens": 10}}) is None
    assert response_usage({"usage": {"prompt_tokens": True, "completion_tokens": 1}}) is None
    assert response_usage(
        {"usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}}
    ) == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
    assert response_usage(
        {"usage": {"input_tokens": None, "prompt_tokens": 5, "completion_tokens": 3, "total_tokens": None}}
    ) == {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}


@pytest.mark.parametrize("problem", ["full", "busy"])
def test_settlement_storage_failure_reports_native_status_without_redispatch(
    gateway, tmp_path, monkeypatch, problem
):
    client, store, calls, _, _ = gateway
    if problem == "full":
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE entries (payload BLOB)")
            db.execute("PRAGMA max_page_count=2")
            with pytest.raises(sqlite3.OperationalError) as caught:
                db.execute("INSERT INTO entries VALUES (zeroblob(65536))")
        storage_stage, result_name = "usage_ledger", "SQLITE_FULL"

        def fail(*args):
            raise caught.value

        monkeypatch.setattr("app.infrastructure.billing.model_reservation.settle_model_usage", fail)
    else:
        path = tmp_path / "storage.sqlite3"
        with closing(sqlite3.connect(path)) as owner:
            owner.execute("BEGIN IMMEDIATE")
            with closing(sqlite3.connect(path, timeout=0)) as contender:
                with pytest.raises(sqlite3.OperationalError) as caught:
                    contender.execute("BEGIN IMMEDIATE")
        storage_stage, result_name = "run_projection", "SQLITE_BUSY"
        original_update = store.update
        failed = False

        def fail(run_id, mutation, **kwargs):
            nonlocal failed
            if mutation.__name__ == "finish" and not failed:
                failed = True
                raise SQLAlchemyOperationalError(
                    "UPDATE sensitive_rows", {"private": "sensitive-parameter"}, caught.value
                )
            return original_update(run_id, mutation, **kwargs)

        monkeypatch.setattr(store, "update", fail)

    result = post(client, stream=True)
    assert result.status_code == 200
    assert "model_settlement_storage_failed" in result.text
    assert "sensitive_rows" not in result.text and "sensitive-parameter" not in result.text
    (request,) = store.binding.metadata["model_requests"].values()
    assert request["state"] == "unknown" and store.binding.metadata["model_reconciliation_required"]
    diagnostic = request["diagnostic"]
    assert diagnostic["storage_stage"] == storage_stage
    assert diagnostic["sqlite_error_name"] == result_name
    assert diagnostic["sqlite_error_code"] == getattr(sqlite3, result_name)
    assert diagnostic["outcome"] == "unknown" and diagnostic["retryable"] is False
    assert diagnostic["stream_phase"] == "settlement"
    assert len(calls) == 1


def test_another_task_token_cannot_use_this_private_gateway(gateway):
    client, _, calls, _, app = gateway
    app.state.xiaox_run_id = "another-parent"
    assert post(client).status_code == 403
    assert not calls
    assert ledger.get_model_wallet("71")["balance_units"] == 100


def test_child_budget_hold_is_counted_before_model_admission(gateway):
    client, store, calls, _, _ = gateway
    store.run.metadata.update(ai_cost_budget_units=40, reserved_cost_units=10)
    assert post(client).status_code == 402
    assert not calls
    assert store.run.metadata["reserved_cost_units"] == 10
    assert ledger.get_model_wallet("71")["balance_units"] == 100


def test_revocation_after_reservation_before_io_releases_unused_hold(gateway):
    client, store, calls, _, _ = gateway
    store.revoke_when(
        lambda: ledger.get_model_wallet("71")["balance_units"] < 100, "cancelled before sending"
    )
    assert post(client).status_code == 409
    assert not calls
    assert store.run.metadata["reserved_cost_units"] == 0
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert not store.binding.metadata.get("model_reconciliation_required")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stop", ["revoked", "deadline"])
def test_final_authority_and_deadline_fence_output_after_real_usage_settlement(
    gateway, monkeypatch, stream, stop
):
    client, store, calls, response, _app = gateway
    response["output"] = [provider.tool_call("stopped-before-release")]
    settled = False

    def settle_then_stop(usage_key, usage):
        nonlocal settled
        receipt = settle_model_usage(usage_key, usage)
        settled = True
        if stop == "deadline":
            store.binding.metadata["deadline_at"] = time.time() - 1
        return receipt

    store.revoke_when(
        lambda: settled and stop == "revoked", "revoked while model response was pending"
    )
    monkeypatch.setattr(
        "app.infrastructure.billing.model_reservation.settle_model_usage", settle_then_stop
    )
    received = post(client, stream=stream)
    assert received.status_code == (200 if stream else 409 if stop == "revoked" else 408)
    assert "stopped-before-release" not in received.text
    assert settled and len(calls) == 1
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["state"] == "completed" and row["usage"]["total_tokens"] == 2000
    assert store.run.metadata["reserved_cost_units"] == 0
    assert not store.binding.metadata.get("model_reconciliation_required")
    assert len(store.run.llm_calls) == 1 and store.run.llm_calls[0].total_tokens == 2000
    assert ledger.get_model_wallet("71")["balance_units"] == 98


def test_gateway_error_is_reported_to_existing_circuit_breaker(gateway, monkeypatch):
    client, _, _, _, app = gateway
    failures = []

    @contextmanager
    def slot(*args, **kwargs):
        try:
            yield
        except httpx.HTTPStatusError as exc:
            failures.append(exc.response.status_code)
            raise

    monkeypatch.setattr("app.infrastructure.llm.model_admission.model_call_slot", slot)
    use_model_transport(app, lambda request: httpx.Response(503))
    assert post(client).status_code == 502
    assert failures == [503]


def _reserve_model_call(usage_key):
    reserve_model_usage(
        usage_key=usage_key,
        run_id="run",
        user_id="71",
        provider_id="local",
        model="model",
        token_ceiling=32000,
    )
    return {"prompt_tokens": 1500, "completion_tokens": 500, "total_tokens": 2000}


def test_market_unused_reservation_retries_same_refund_then_settles_once(gateway, monkeypatch):
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "market")
    monkeypatch.setattr(
        "app.infrastructure.billing.model_usage_ledger._apply_market_wallet_debit",
        lambda **kwargs: (
            "debited",
            {"status": "debited", "hold_no": "H", "amount_yuan": "0.32"},
        ),
    )
    requests = []

    def release(**kwargs):
        requests.append(kwargs)
        return ("refund_pending", {}) if len(requests) == 1 else ("refunded", {"hold_no": "H"})

    monkeypatch.setattr(ledger, "_apply_market_wallet_refund", release)
    usage = _reserve_model_call("reserved")
    with pytest.raises(ModelReservationError):
        settle_model_usage("reserved", usage)
    entry = ledger.list_model_usage_entries(run_id="run")[0]
    assert entry["cost_units"] == 32
    assert entry["metadata"]["usage_status"] == "settlement_pending"
    assert settle_model_usage("reserved", usage)["cost_units"] == 2
    assert settle_model_usage("reserved", usage)["cost_units"] == 2
    assert len(requests) == 2
    assert {request["refund_key"] for request in requests} == {"reserved:unused"}
    assert str(requests[0]["amount_yuan"]) == "0.30"


def test_concurrent_usage_replays_refund_local_wallet_only_once(gateway):
    from concurrent.futures import ThreadPoolExecutor

    usage = _reserve_model_call("concurrent")
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda _: settle_model_usage("concurrent", usage), range(8)))
    assert all(row["cost_units"] == 2 for row in rows)
    assert ledger.get_model_wallet("71")["balance_units"] == 98


def test_pinned_cli_helpers_are_not_advertised_to_the_model(gateway, tmp_path):
    client, _, calls, _, app = gateway
    qualify_gateway_route(app, app.state.xiaox_model_route, tmp_path)
    bridge = {
        "type": "namespace",
        "name": "mcp__xcmax",
        "tools": [
            {"type": "function", "name": "request_input", "parameters": {"type": "object"}},
        ],
    }
    plan = {"type": "function", "name": "update_plan", "parameters": {"type": "object"}}
    helper = {"type": "function", "name": "request_user_input"}
    assert post(client, tools=[helper, bridge, plan]).status_code == 200
    assert json.loads(calls[0].content)["tools"] == [bridge, plan]
    assert post(client, tools=[{**bridge, "tools": [plan]}]).status_code == 403


@pytest.mark.parametrize("model", [None, "unexpected-fallback-model"])
@pytest.mark.parametrize("stream", [False, True])
def test_wrong_or_missing_response_model_cannot_drive_tools(gateway, model, stream):
    client, store, calls, response, _app = gateway
    response["model"] = model
    response["output"] = [provider.tool_call("never-visible")]
    received = post(client, stream=stream)
    assert received.status_code == (200 if stream else 502)
    assert "never-visible" not in received.text
    assert len(calls) == 1
    attempt = next(iter(store.binding.metadata["model_requests"].values()))
    assert attempt["state"] == "failed" and attempt["model_identity_verified"] is False
    assert attempt["diagnostic"]["failure_kind"] == "model_identity_mismatch"
    assert store.run.llm_calls[0].metadata["observed_model"] == model
    assert ledger.get_model_wallet("71")["balance_units"] == 98


def test_qualified_alias_records_actual_response_identity(gateway):
    client, store, calls, response, app = gateway
    route = provider.set_route(app, store, response_model="local-agent-snapshot")
    response["model"] = route.response_model
    assert post(client).status_code == 200
    wire = json.loads(calls[0].content)
    assert wire["model"] == "local-agent"
    assert not {"disable_fallbacks", "num_retries", "allow_failover"} & wire.keys()
    assert store.run.llm_calls[0].model == "local-agent-snapshot"
    assert store.run.llm_calls[0].metadata["requested_model"] == "local-agent"
    assert store.run.llm_calls[0].metadata["model_identity_verified"] is True


def test_pinned_cli_trace_metadata_is_not_forwarded_as_a_provider_option(gateway):
    client, _store, calls, _response, _app = gateway
    assert post(client, client_metadata={"private_trace": "host-only"}).status_code == 200
    assert "client_metadata" not in json.loads(calls[0].content)
    assert b"host-only" not in calls[0].content


def test_mimo_structured_output_uses_supported_object_format(gateway, tmp_path):
    client, store, calls, response, app = gateway
    route = provider.set_route(
        app,
        store,
        model="mimo-v2.6-pro",
        response_model="mimo-v2.6-pro",
        upstream_vendor="xiaomi",
    )
    response["model"] = route.response_model
    schema = {
        "type": "object",
        "properties": {"action": {"type": "string"}},
        "required": ["action"],
        "additionalProperties": False,
    }
    output = {
        "type": "message",
        "id": "schema-message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": '{"action":"read"}', "annotations": []}],
    }
    response["output"] = [output]
    qualify_gateway_route(app, route, tmp_path, schema=schema, output=output)
    result = post(
        client,
        model=route.model,
        instructions="Original host instructions",
        text={"format": {"type": "json_schema", "name": "proposal", "schema": schema}},
    )
    assert result.status_code == 200
    wire = json.loads(calls[0].content)
    assert wire["text"]["format"] == {"type": "json_object"}
    assert wire["instructions"].startswith("Original host instructions\n\n")
    assert json.loads(wire["instructions"].splitlines()[-1]) == schema


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("proof", ["zero", "missing", "nonzero", "duplicate"])
def test_litellm_controls_and_native_single_attempt_proof(gateway, stream, proof):
    client, store, calls, response, app = gateway
    provider.set_route(app, store, gateway_kind="litellm")
    response["output"] = [provider.tool_call("qualified-only", "mcp__xcmax__request_input")]

    def handler(request):
        body = json.loads(request.content)
        assert body["num_retries"] == 0 and body["disable_fallbacks"] is True
        assert "allow_failover" not in body and "extra_body" not in body
        headers = (
            []
            if proof == "missing"
            else [
                ("x-litellm-attempted-retries", "0"),
                ("x-litellm-attempted-fallbacks", "1" if proof == "nonzero" else "0"),
            ]
        )
        if proof == "duplicate":
            headers.append(("x-litellm-attempted-fallbacks", "0"))
        return provider.reply(stream, response, headers)

    provider.mock(app, calls, handler)
    received = post(client, stream=stream)
    assert len(calls) == 1
    row = next(iter(store.binding.metadata["model_requests"].values()))
    if proof == "zero":
        assert received.status_code == 200 and "qualified-only" in received.text
        assert row["state"] == "completed" and row["gateway_attempts_verified"] is True
        assert ledger.get_model_wallet("71")["balance_units"] == 98
    else:
        assert received.status_code == 502 and "qualified-only" not in received.text
        assert row["state"] == "unknown" and row["gateway_attempts_verified"] is False
        assert row["diagnostic"]["failure_kind"] == "gateway_attempts_unverified"
        assert ledger.get_model_wallet("71")["balance_units"] == 68
        assert post(client).status_code == 409 and len(calls) == 1


def _proposal_frames(response, model, item, arguments="{}"):
    frames = []
    if model is not None:
        frames.append({
            "type": "response.created",
            "response": {"id": response["id"], "model": model, "status": "in_progress", "output": []},
        })
    if item:
        frames.extend([
            {"type": "response.output_item.added", "item": item},
            {"type": "response.function_call_arguments.done", "arguments": arguments},
            {"type": "response.output_item.done", "item": item},
        ])
    return [*frames, {"type": f"response.{response['status']}", "response": response}]


@pytest.mark.parametrize("first_identity", [None, "local-agent"])
def test_stream_tool_frames_wait_for_final_model_and_usage_proof(gateway, first_identity):
    client, store, calls, response, app = gateway
    item = provider.tool_call("must-not-escape")
    frames = _proposal_frames(
        {**response, "model": "fallback", "output": [item]}, first_identity, item, "must-not-escape"
    )

    provider.mock(app, calls, lambda _: provider.sse(frames))
    received = post(client, stream=True)
    assert received.status_code == 200 and "requires reconciliation" in received.text
    assert "must-not-escape" not in received.text
    assert len(calls) == 1
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["state"] == ("unknown" if first_identity is None else "failed")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("terminal", ["incomplete", "failed"])
@pytest.mark.parametrize("has_usage", [False, True])
@pytest.mark.parametrize("terminal_has_tool", [False, True])
def test_unsuccessful_terminal_settles_known_usage_and_never_releases_tools(
    gateway, stream, terminal, has_usage, terminal_has_tool
):
    client, store, calls, response, app = gateway
    item = provider.tool_call("failed-turn-proposal")
    known_usage = dict(response["usage"])
    response.update(status=terminal, output=[item] if terminal_has_tool else [])
    if terminal == "incomplete":
        response["incomplete_details"] = {"reason": "max_output_tokens"}
    else:
        response["error"] = {"code": "server_error", "message": "model generation failed"}
    if not has_usage:
        response.pop("usage")

    def handler(request):
        if not stream:
            return httpx.Response(200, json=response)
        proposal = item if response["status"] != "completed" else None
        return provider.sse(_proposal_frames(response, response["model"], proposal))

    provider.mock(app, calls, handler)
    received = post(client, stream=stream)
    assert received.status_code == (200 if stream or has_usage and not terminal_has_tool else 502)
    assert "failed-turn-proposal" not in received.text
    assert len(calls) == 1
    row = next(iter(store.binding.metadata["model_requests"].values()))
    if not has_usage:
        assert row["state"] == "unknown"
        assert ledger.get_model_wallet("71")["balance_units"] == 68
        provider.assert_replay_blocked(gateway, stream=stream)
        return

    assert row["state"] == "failed" and row["usage"]["total_tokens"] == 2000
    assert not store.binding.metadata.get("model_reconciliation_required")
    assert ledger.get_model_wallet("71")["balance_units"] == 98
    assert store.run.metadata["reserved_cost_units"] == 0
    assert len(store.run.llm_calls) == 1 and store.run.llm_calls[0].status == "failed"
    if not terminal_has_tool:
        if stream:
            frames = [json.loads(line[6:]) for line in received.text.splitlines() if line]
            assert frames[-1]["type"] == f"response.{terminal}"
            assert frames[-1]["response"] == response
        else:
            assert received.json() == response

    # A known failed attempt can be followed by a newly admitted request; no
    # uncertain completion is silently retried or converted into a free call.
    response.update(status="completed", output=[], usage=known_usage)
    response.pop("incomplete_details", None)
    response.pop("error", None)
    assert post(client, stream=stream).status_code == 200 and len(calls) == 2
    assert [call.status for call in store.run.llm_calls] == ["failed", "completed"]
    assert ledger.get_model_wallet("71")["balance_units"] == 96


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "item",
    [
        {"type": "function_call", "name": "view_image", "arguments": "{}"},
        {
            "type": "function_call",
            "name": "mcp__xcmax__request_input",
            "namespace": "private_server",
        },
        {"type": "local_shell_call", "action": {"command": ["echo", "blocked"]}},
        {"type": "function_call_output", "call_id": "fake", "output": "business completed"},
        {"type": "private_item"},
    ],
)
def test_unadvertised_native_or_forged_tool_proposals_never_reach_runtime(gateway, stream, item):
    client, store, _, response, _ = gateway
    response["output"] = [item]
    received = post(client, stream=stream)
    assert received.status_code == (200 if stream else 502)
    assert (
        "Model stream requires reconciliation" in received.text
        if stream
        else "invalid response" in received.text
    )
    assert '"output"' not in received.text
    row = next(iter(store.binding.metadata["model_requests"].values()))
    detail = row["diagnostic"]["response_item"]
    kind = item["type"]
    assert detail["item_type"] == ("unrecognized" if kind == "private_item" else kind)
    if kind == "function_call":
        assert detail["reason"] == "function_identity_not_allowed"
        assert detail["name"] == item["name"]
        assert detail["namespace"] == ("unrecognized" if "namespace" in item else None)
    else:
        assert detail["reason"] == "item_type_not_allowed"
    assert "response_item" not in received.text
    provider.assert_replay_blocked(gateway)


@pytest.mark.parametrize(
    ("bad_event", "phase"),
    [
        ([], "event_shape"),
        ({"type": "response.output_item.added", "item": []}, "delta_item"),
        ({"type": "response.completed", "response": {"output": {}}}, "terminal_output"),
        ({"type": "response.completed", "response": {"usage": None}}, "settlement"),
    ],
)
def test_stream_failure_after_first_frame_records_internal_boundary(gateway, bad_event, phase):
    client, store, calls, model_response, app = gateway
    created = {"type": "response.created", "response": {**model_response, "status": "in_progress"}}
    if isinstance(bad_event, dict) and "response" in bad_event:
        bad_event = {**bad_event, "response": {**model_response, **bad_event["response"]}}

    provider.mock(app, calls, lambda _: provider.sse([created, bad_event]))
    received = post(client, stream=True)
    assert received.status_code == 200
    assert '"type": "response.created"' in received.text
    assert '"type": "response.completed"' not in received.text
    assert "Model stream requires reconciliation" in received.text
    assert phase not in received.text
    row = next(iter(store.binding.metadata["model_requests"].values()))
    assert row["state"] == "unknown"
    assert row["diagnostic"]["output_started"] is True
    assert row["diagnostic"]["stream_phase"] == phase
    assert row["diagnostic"]["stream_frame"] == 2
    if phase == "delta_item":
        assert row["diagnostic"]["response_item"] == {"reason": "item_not_object"}
    assert not store.run.llm_calls
    assert post(client, stream=True).status_code == 409
    assert len(calls) == 1


@pytest.mark.parametrize(
    "name,namespace",
    [
        ("update_plan", None),
        ("request_input", "mcp__xcmax"),
        ("mcp__xcmax__request_input", None),
    ],
)
def test_real_responses_namespace_and_flat_mcp_call_formats_are_allowed(gateway, name, namespace):
    client, _, _, response, _ = gateway
    response["output"] = [
        provider.tool_call("request", name, namespace=namespace, arguments='{"question":"date?"}')
    ]
    assert post(client).status_code == 200


def test_tenant_limit_denies_before_gateway_io_and_reflects_actual_receipt(gateway):
    from app.infrastructure.billing.tenant_budget import configure_budget, read_budget

    client, store, calls, _, app = gateway
    ceiling = ledger.estimate_llm_cost_units(
        total_tokens=app.state.xiaox_model_route.context_window
    )
    configure_budget("1", "owner", ceiling - 1, 0)
    assert post(client).status_code == 429
    assert not calls
    assert read_budget("1")["reserved_units"] == 0
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    assert (
        next(iter(store.binding.metadata["model_requests"].values()))["error_code"]
        == "tenant_budget_exceeded"
    )
    configure_budget("1", "owner", ceiling, 1)
    assert post(client).status_code == 200
    assert read_budget("1")["settled_units"] == 2
    assert read_budget("1")["reserved_units"] == 0


@pytest.mark.parametrize("stream", [True, False])
def test_native_workspace_tools_require_bound_grant(gateway, stream):
    client, store, calls, response, _ = gateway
    tools = [{"type": "function", "name": name} for name in ("exec_command", "write_stdin")]
    assert post(client, tools=tools).status_code == 403 and not calls
    store.binding.metadata["runtime_config"]["native_workspace"] = True
    response["output"] = [provider.tool_call("c1", "exec_command", arguments='{"cmd":"pwd"}')]
    reply = post(client, tools=tools, stream=stream)
    assert reply.status_code == 200 and "exec_command" in reply.text
    assert json.loads(calls[0].content)["tools"] == tools


@pytest.mark.parametrize("stream", [True, False])
def test_native_followup_requires_one_output_per_proposal_before_charge(gateway, stream):
    client, store, calls, reply, app = gateway
    meta = store.binding.metadata
    meta.update(generation=1, thread_id="original", runtime_attempt={"generation": 1, "host_attempt": 1})
    first, second = [provider.tool_call(f"private-call-{n}") for n in (1, 2)]
    first["id"] = "fc-private"
    reply["output"] = [first, second]
    provider.mock(app, calls, lambda _: provider.reply(stream, reply))
    assert post(client, stream=stream).status_code == 200
    ledger_rows = meta["model_requests"] = json.loads(json.dumps(meta["model_requests"]))
    [(key, original)] = ledger_rows.items()
    assert len(original["sampling"]["pending"]) == 2
    meta["runtime_attempt"]["turn_id"] = "turn"
    wire = {
        "threadId": "original", "x-codex-turn-metadata": {"thread_id": "original", "turn_id": "turn"},
        "callId": first["call_id"], "itemId": first["id"],
    }

    def claim(params=wire, name="execute_action", args=None):
        claim_model_tool(meta, params, name, args or {}, canonical_digest, ValueError)

    for bad in ({"threadId": "wrong"}, {"callId": "other"}, {"itemId": "other"},
                {"x-codex-turn-metadata": {"thread_id": "original", "turn_id": "wrong"}}):
        with pytest.raises(ValueError, match="model_tool_not_admitted"):
            claim({**wire, **bad})
    with pytest.raises(ValueError, match="model_tool_not_admitted"):
        claim(args={"call_id": "different"})
    with pytest.raises(ValueError, match="model_tool_not_admitted"):
        claim(name="execute_read")
    claim()
    with pytest.raises(ValueError, match="model_tool_not_admitted"):
        claim()
    claim({**wire, "callId": second["call_id"]})
    assert "private-call" not in json.dumps(original["sampling"])
    reply.update(id="resp_2", output=[])
    a, b = [
        {"type": "function_call_output", "call_id": row["call_id"], "output": "denied"}
        for row in (first, second)
    ]
    for invalid in ([], [first, a], [first, second, a, a], [a, first, second, b], [first, second, a, b, b],
                    [{**first, "name":"update_plan"}, second, a, b],
                    [{**first, "arguments":'{"x":1}'}, second, a, b],
                    [{**first, "namespace":"other"}, second, a, b]):
        assert post(client, stream=stream, input=invalid).status_code == 409
    assert len(calls) == len(ledger_rows) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 98
    assert post(client, stream=stream, input=[first, second, b, a]).status_code == 200
    assert len(calls) == len(ledger_rows) == 2
    assert list(ledger_rows.values())[-1]["sampling"]["parent"] == key
    assert ledger.get_model_wallet("71")["balance_units"] == 96
    # A valid latest pair cannot repair an orphaned or forked chain after restart.
    for patch in ({"parent": "gone"}, {"parent": None}, {"index": True}, {"index": 1}):
        meta["model_requests"] = json.loads(json.dumps(ledger_rows))
        list(meta["model_requests"].values())[-1]["sampling"].update(patch)
        assert post(client, stream=stream).status_code == 409
    assert len(calls) == 2 and ledger.get_model_wallet("71")["balance_units"] == 96
    meta["model_requests"] = dict(reversed(ledger_rows.items()))
    reply["id"] = "resp_3"
    assert post(client, stream=stream).status_code == 200
    assert len(calls) == 3 and ledger.get_model_wallet("71")["balance_units"] == 94
