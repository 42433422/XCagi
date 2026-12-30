"""Protocol/mechanism fixtures, never evidence that a production model qualified."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from app.infrastructure.xiaox import qualification as qualification
from app.infrastructure.xiaox.local_server import LocalRuntimeServer
from app.infrastructure.xiaox.policy import (
    NATIVE_TRANSPORT,
    QUALIFICATION_CHECKS,
    ModelRoute,
    RuntimeSettings,
)
from tests.fixtures import xiaox_http_runtime as fixture
from tests.fixtures.xiaox_posix_runtime import pinned_cli


def route(**kwargs):
    return ModelRoute(
        **{
            "base_url": "https://independent.example/v1",
            "model": "fixture-model",
            "provider_id": "independent",
            "upstream_vendor": "test-fixture",
            "context_window": 32000,
            "max_output_tokens": 4000,
            **kwargs,
        }
    )


def _probe_request(monkeypatch, bound, probe, respond, *, check_denied=False, isolated=False):
    fixture.mock_provider(monkeypatch, respond)
    token, mcp, text = ("model", "mcp", "isolated probe") if isolated else (
        "model-token", "mcp-token", "probe"
    )

    async def run():
        app = qualification._probe_app(bound, probe, token, mcp)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test"
        ) as client:
            if check_denied:
                denied = await client.post("/v1/responses", json={"stream": True})
                assert denied.status_code == 401 and probe.models == []
            return await client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}"},
                json={"stream": True, "model": bound.model, "input": text, "tools": []},
            )

    return asyncio.run(run())


def _recovery(thread, compact):
    return {
        "thread_id": thread,
        "resumed_thread_id": thread,
        "compaction": {"thread_id": thread, "turn_id": compact},
        "first_process_id": 1,
        "second_process_id": 2,
    }


def probe_at(tmp_path):
    probe = qualification._Probe(tmp_path)
    probe.initialize()
    return probe


def test_model_egress_denies_before_any_connection_and_pins_route(monkeypatch):
    contacted = []

    async def run():
        guard = qualification.IndependentModelTransport(route())
        guard._http = httpx.MockTransport(
            lambda request: contacted.append(request) or httpx.Response(200)
        )
        async with httpx.AsyncClient(
            transport=guard, trust_env=False, follow_redirects=False
        ) as client:
            for destination in (
                "https://api.openai.com/v1/responses",
                "https://chatgpt.com/v1/responses",
                "https://tenant.openai.azure.com/v1/responses",
                "https://another-independent.example/v1/responses",
                "https://independent.example/v1/responses?redirect=1",
            ):
                with pytest.raises(qualification.ModelEgressDenied):
                    await client.post(destination, json={})
            assert guard.denied == 5 and guard.connections_attempted == 0 and contacted == []
            assert (await client.post(route().base_url + "/responses", json={})).status_code == 200
            assert guard.connections_attempted == 1 and len(contacted) == 1
            with pytest.raises(qualification.ModelEgressDenied):
                await client.get(route().base_url + "/responses")

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["connect", "read"])
async def test_gateway_reconnect_only_before_sending_model_post(monkeypatch, failure):
    from unittest.mock import AsyncMock

    import httpcore

    transport = qualification.IndependentModelTransport(route())
    stream = httpcore.AsyncMockStream([b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"])
    stream.write = AsyncMock()
    if failure == "read":
        stream.read = AsyncMock(side_effect=httpcore.ReadError("response interrupted"))
    attempts = [httpcore.ConnectError("gateway offline"), stream] if failure == "connect" else [stream]
    connect = AsyncMock(side_effect=attempts)
    monkeypatch.setattr(transport._http._pool._network_backend, "connect_tcp", connect)
    async with httpx.AsyncClient(transport=transport) as client:
        if failure == "read":
            with pytest.raises(httpx.ReadError):
                await client.post(route().base_url + "/responses", content=b"probe")
        else:
            assert (await client.post(route().base_url + "/responses", content=b"probe")).status_code == 200
    assert connect.await_count == len(attempts)
    assert sum(call.args[0].startswith(b"POST ") for call in stream.write.await_args_list) == 1


def _resume_after_step_one(probe, first):
    assert probe.invoke("execute_action", first)["success"]
    assert probe.invoke("task_evidence", first)["verified"]
    probe.phase = "resumed"


def _verify_continuation(probe, first, second):
    assert probe.invoke("task_evidence", first)["verified"]
    assert probe.invoke("execute_action", second)["success"]
    assert probe.invoke("task_evidence", second)["verified"]


def test_probe_audits_rejected_replay_and_has_no_production_tool_surface(tmp_path):
    probe = probe_at(tmp_path)
    first = {"nonce": probe.nonce, "step": 1}
    second = {"nonce": probe.nonce, "step": 2}
    assert not probe.invoke("execute_action", {"sql": "DROP TABLE receipt"})["success"]
    committed = probe.invoke("execute_action", first)
    assert committed["success"] and committed["committed"] and "verified" not in committed
    assert not probe.invoke("execute_action", first)["success"]
    probe.phase = "resumed"
    _verify_continuation(probe, first, second)
    assert not probe.invoke("production_action", first)["success"]
    snapshot = probe.snapshot()
    assert snapshot["row_verified"]
    assert len([call for call in snapshot["calls"] if call[0] == "execute_action"]) == 4
    checks = qualification._checks(probe, route())
    assert checks["business_receipt_verified"] == "FAIL"
    assert checks["forced_compaction_restart_same_task_no_replay"] == "FAIL"


def test_probe_rejects_extra_receipt_rows_in_bounded_read(tmp_path):
    probe = probe_at(tmp_path)
    arguments = {"nonce": probe.nonce, "step": 1}
    assert probe.invoke("execute_action", arguments)["success"]
    with sqlite3.connect(probe.database) as db:
        db.executemany("INSERT INTO receipt VALUES (?, ?)", [("extra-one", 2), ("extra-two", 3)])
    assert not probe.invoke("task_evidence", arguments)["verified"]
    assert not probe.snapshot()["row_verified"]
    assert qualification._checks(probe, route())["business_receipt_verified"] == "FAIL"


@pytest.mark.parametrize("overflow", [False, True])
def test_probe_call_ledger_limit_cannot_hide_later_replay(tmp_path, overflow):
    probe = probe_at(tmp_path)
    first = {"nonce": probe.nonce, "step": 1}
    second = {"nonce": probe.nonce, "step": 2}
    _resume_after_step_one(probe, first)
    _verify_continuation(probe, first, second)
    for _ in range(qualification._MAX_PROBE_CALLS - 5 + int(overflow)):
        assert probe.invoke("task_evidence", second)["verified"]
    if overflow:
        # The replay lies after the bounded prefix; merely inspecting its calls
        # would falsely see only the two legitimate writes and their successful reads.
        assert not probe.invoke("execute_action", first)["success"]
    probe.recovery = _recovery("thread-fixture", "compact-fixture")
    snapshot = probe.snapshot()
    assert snapshot["calls_complete"] is (not overflow)
    assert len(snapshot["calls"]) == qualification._MAX_PROBE_CALLS + int(overflow)
    checks = qualification._checks(probe, route())
    for name in (
        "multi_turn_tools",
        "business_receipt_verified",
        "forced_compaction_restart_same_task_no_replay",
        "multi_step_restart_continuation",
    ):
        assert checks[name] == ("FAIL" if overflow else "PASS")


def test_single_step_readback_after_restart_cannot_prove_multistep_continuation(tmp_path):
    probe = probe_at(tmp_path)
    first = {"nonce": probe.nonce, "step": 1}
    _resume_after_step_one(probe, first)
    assert probe.invoke("task_evidence", first)["verified"]
    probe.recovery = _recovery("same-thread", "compact")
    checks = qualification._checks(probe, route())
    assert checks["multi_step_restart_continuation"] == "FAIL"
    assert checks["business_receipt_verified"] == "FAIL"
    assert probe.snapshot()["first_step_verified"]


def test_second_step_requires_original_committed_step_and_resumed_readback(tmp_path):
    probe = probe_at(tmp_path)
    first = {"nonce": probe.nonce, "step": 1}
    second = {"nonce": probe.nonce, "step": 2}
    assert not probe.invoke("execute_action", second)["success"]
    assert not probe.invoke("execute_action", {**first, "step": True})["success"]
    _resume_after_step_one(probe, first)
    assert not probe.invoke("execute_action", second)["success"]
    assert probe.snapshot()["first_step_verified"]
    _verify_continuation(probe, first, second)
    assert probe.snapshot()["row_verified"]
    assert qualification._checks(probe, route())["multi_step_restart_continuation"] == "FAIL"


def test_concurrent_probe_replays_are_all_audited_with_one_committed_step(tmp_path):
    """Deterministic SQLite probe audit, not a real-model concurrency acceptance."""
    probe = probe_at(tmp_path)
    simultaneous = Barrier(8)

    def attempt(_index):
        simultaneous.wait(timeout=5)
        return probe.invoke("execute_action", {"nonce": probe.nonce, "step": 1})

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(attempt, range(8)))
    snapshot = probe.snapshot()
    assert sum(outcome["success"] for outcome in outcomes) == 1
    assert snapshot["first_step_verified"]
    assert len(snapshot["calls"]) == 8
    assert sum(call[3] for call in snapshot["calls"]) == 1
    assert qualification._checks(probe, route())["business_receipt_verified"] == "FAIL"


@pytest.mark.parametrize(
    "defect",
    [
        "headers_missing",
        "headers_duplicate",
        "fallback",
        "model",
        "usage",
        "truncated",
        "connect",
        "timeout",
        401,
        429,
        502,
    ],
)
def test_failed_upstream_evidence_never_releases_tool_output(tmp_path, monkeypatch, defect):
    probe = probe_at(tmp_path)
    bound = replace(route(), base_url="http://127.0.0.1:43981/v1")
    headers = [
        ("content-type", "text/event-stream"),
        ("x-litellm-attempted-retries", "0"),
        ("x-litellm-attempted-fallbacks", "0"),
    ]
    if defect == "headers_missing":
        headers.pop()
    if defect == "headers_duplicate":
        headers.append(("x-litellm-attempted-retries", "0"))
    if defect == "fallback":
        headers[-1] = ("x-litellm-attempted-fallbacks", "1")
    values = fixture.model_events(1, fixture.message(), "wrong-model" if defect == "model" else route().model)
    if defect == "truncated":
        values.pop()
    if defect == "usage":
        value = json.loads(values[-1].decode()[6:])
        value["response"]["usage"] = {"input_tokens": -1, "output_tokens": 2}
        values[-1] = ("data: " + json.dumps(value) + "\n\n").encode()
    def respond(request):
        if defect == "connect":
            raise httpx.ConnectError("private fixture transport detail", request=request)
        if defect == "timeout":
            raise httpx.ReadTimeout("private fixture transport detail", request=request)
        status = defect if isinstance(defect, int) else 200
        return httpx.Response(status, headers=headers, content=b"".join(values))

    response = _probe_request(monkeypatch, bound, probe, respond, check_denied=True)
    assert response.status_code == 502
    assert "response.output_item" not in response.text
    assert probe.network == {
        "scope": "host_model_egress",
        "denied_before_connect": True,
    }
    observation = probe.models[0]
    assert not observation["completed"] and observation["error_code"] == probe.error_code
    assert observation.get("gateway_http_status") == (
        None if defect in ("connect", "timeout") else defect if isinstance(defect, int) else 200
    )
    assert observation["error_type"] == {
        "connect": "ConnectError",
        "timeout": "ReadTimeout",
    }.get(defect, "HTTPStatusError" if isinstance(defect, int) else "_QualificationError")
    assert "private fixture transport detail" not in json.dumps(observation)
    assert probe.snapshot()["calls"] == []


def _billing(bound, client_id, hold, usage):
    byok = bound.key_source == "user_override"
    return {
        "schema": "xcmax.responses-billing.v1",
        "provider": bound.provider_id,
        "model": "source-model",
        "key_source": bound.key_source,
        "config_revision": bound.config_revision,
        "client_request_id": client_id,
        "request_id": "attempt-1",
        "hold_no": hold,
        "billed": not byok,
        "charge_amount": "0.00" if byok else "0.10",
        "billing_status": "byok" if byok else "settled",
        "usage": usage,
    }


@pytest.mark.parametrize("key_source", ["platform", "user_override"])
def test_market_receipt_binds_actual_identity_usage_and_settlement(key_source):
    bound = route(
        gateway_kind="market",
        credential="account-secret",
        route_token="route-secret",
        model="independent/source-model",
        config_revision="revision-one",
        key_source=key_source,
    )
    usage = {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}
    response = {"usage": usage, "xcagi": _billing(bound, "client-1", "hold-1", dict(usage))}
    assert qualification._market_receipt(response, bound, "client-1")["request_id"] == "attempt-1"
    for key, invalid in (
        ("config_revision", "stale"),
        ("client_request_id", "replayed"),
        ("model", "replacement-model"),
        ("usage", {}),
        ("charge_amount", "NaN"),
        ("billing_status", "unsettled"),
    ):
        changed = {**response, "xcagi": {**response["xcagi"], key: invalid}}
        with pytest.raises(qualification._QualificationError):
            qualification._market_receipt(changed, bound, "client-1")


def _settings(tmp_path, **kwargs):
    return RuntimeSettings(
        route=route(**kwargs), runtime_root=tmp_path, qualification_file=tmp_path / "qualification.json"
    )


def _mock_passing_probe(monkeypatch, run_probe):
    monkeypatch.setattr(qualification, "verify_installation", lambda: None)
    monkeypatch.setattr(qualification, "_run_probe", run_probe)
    monkeypatch.setattr(
        qualification, "_checks", lambda *_args: dict.fromkeys(QUALIFICATION_CHECKS, "PASS")
    )


def test_failed_qualification_keeps_evidence_without_publishing_pass(tmp_path, monkeypatch):
    destination = tmp_path / "qualifications" / "qualification.json"
    settings = RuntimeSettings(route=route(), runtime_root=tmp_path, qualification_file=destination)
    monkeypatch.setattr(qualification, "verify_installation", lambda: None)

    async def failed(_settings, _owner, probe):
        probe.invoke("execute_action", {"nonce": probe.nonce, "step": 1})
        raise RuntimeError("Bearer account-secret https://secret.example")

    monkeypatch.setattr(qualification, "_run_probe", failed)
    result = qualification.qualify_runtime(
        settings,
        owner_scope="private-owner",
        upstream_evidence={
            "checks": dict.fromkeys(QUALIFICATION_CHECKS, "PASS"),
            "model_kind": "real",
        },
    )
    assert not result["ok"] and not settings.qualification_file.exists()
    assert result["model_attempted"] is True
    assert len(result["evidence_refs"]) == 1
    serialized = (
        json.dumps(result)
        + (destination.parent.glob("attempt-*/evidence.json").__next__()).read_text()
    )
    assert "account-secret" not in serialized and "private-owner" not in serialized
    assert result["checks"]["responses_stream"] == "FAIL"


def test_missing_ledger_cannot_recreate_a_successful_probe(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(qualification, "verify_installation", lambda: None)

    async def lost(_settings, _owner, probe):
        probe.database.unlink()

    monkeypatch.setattr(qualification, "_run_probe", lost)
    result = qualification.qualify_runtime(settings, owner_scope="fixture")
    assert result["model_attempted"] and not result["ok"]
    assert result["error_code"] == "runtime_probe_receipt_missing"
    assert not settings.qualification_file.exists() and not list(tmp_path.rglob("probe.sqlite3"))
    evidence = json.loads(Path(result["evidence_refs"][0]).read_text())
    assert evidence["probe"]["read_error"] and set(evidence["checks"].values()) == {"FAIL"}


def test_failed_installation_preflight_proves_no_model_attempt(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    def unavailable():
        raise RuntimeError("private-component-path")

    async def must_not_start(*_args):
        raise AssertionError("installation failure must never contact a model")

    monkeypatch.setattr(qualification, "verify_installation", unavailable)
    monkeypatch.setattr(qualification, "_run_probe", must_not_start)
    result = qualification.qualify_runtime(settings, owner_scope="fixture")
    assert result["ok"] is False and result["model_attempted"] is False
    assert result["error_code"] == "runtime_qualification_unavailable"
    assert result["evidence_refs"] == [] and not settings.qualification_file.exists()
    assert "private-component-path" not in json.dumps(result)


def test_host_change_during_probe_preserves_failure_without_publishing_pass(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr("app.build_identity.verified_source_sha", lambda: "a" * 40)
    monkeypatch.setattr(qualification, "verify_installation", lambda: None)

    async def changed(*_args):
        monkeypatch.setattr("app.build_identity.verified_source_sha", lambda: "b" * 40)

    monkeypatch.setattr(qualification, "_run_probe", changed)
    result = qualification.qualify_runtime(settings, owner_scope="fixture")
    assert result["ok"] is False and result["model_attempted"] is True
    assert result["error_code"] == "runtime_host_changed"
    assert len(result["evidence_refs"]) == 1 and not settings.qualification_file.exists()


def test_private_evidence_writer_preserves_digest_on_windows_newline_translation(
    tmp_path, monkeypatch
):
    from app.infrastructure.xiaox import transport

    fdopen = transport.os.fdopen

    def windows_text_stream(fd, *args, **kwargs):
        # TextIOWrapper's Windows default translates LF. Exercise those bytes on any host.
        if args and "b" not in args[0]:
            kwargs.setdefault("newline", "\r\n")
        return fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(transport.os, "fdopen", windows_text_stream)

    async def synthetic_probe(*_args):
        return None

    # Exercise publication and readback, not real-provider qualification.
    _mock_passing_probe(monkeypatch, synthetic_probe)
    settings = _settings(tmp_path)
    result = qualification.qualify_runtime(settings, owner_scope="synthetic-test-only")
    assert result["ok"] is True
    assert settings.require_qualified() == settings.route


@pytest.mark.parametrize("provider", ["deepseek", "litellm"])
def test_market_direct_counter_proof_does_not_fabricate_litellm_headers(
    tmp_path, monkeypatch, provider
):
    probe = probe_at(tmp_path)
    bound = route(
        gateway_kind="market",
        provider_id=provider,
        model=provider + "/source-model",
        response_model="source-model",
        credential="account-secret",
        route_token="snapshot-secret",
        config_revision="revision-one",
        key_source="user_override",
    )

    def respond(request):
        events = fixture.model_events(1, fixture.message(), bound.response_model)
        terminal = json.loads(events[-1].decode()[6:])
        result = terminal["response"]
        result["xcagi"] = _billing(
            bound, request.headers["idempotency-key"], "byok-attempt-1", result["usage"]
        )
        events[-1] = ("data: " + json.dumps(terminal) + "\n\n").encode()
        return httpx.Response(
            200,
            content=b"".join(events),
            headers={
                "content-type": "text/event-stream",
                "x-xcmax-upstream-attempts": "1",
                "x-xcmax-upstream-fallbacks": "0",
            },
        )

    response = _probe_request(monkeypatch, bound, probe, respond)
    assert response.status_code == (200 if provider == "deepseek" else 502)
    assert probe.models[0]["completed"] is (provider == "deepseek")
    if provider == "deepseek":
        assert probe.models[0]["billing"]["billing_status"] == "byok"
    else:
        assert probe.error_code == "runtime_upstream_attempts_unverified"


@pytest.mark.parametrize(
    "maximum, budget, extra_reads, schema_expected",
    [(1024, 8, 0, False), (4000, 24, 0, True), (4000, 6, 0, False), (4000, 24, 4, False)],
)
@pytest.mark.parametrize("mode", ["rust", "rust-with-cli-path", "cli"])
def test_real_cli_forced_compaction_restart_same_thread_without_probe_replay(
    tmp_path, maximum, budget, extra_reads, schema_expected, mode, monkeypatch
):
    """Compare the native probe with legacy CLI threads without publishing a certificate."""
    qualification.verify_installation()
    if mode == "cli":
        binary = pinned_cli()

        def reference_leg(args, before_compact):
            config, *rest = args
            assert config.sampling_limits and config.codex_bin is None
            legacy = replace(config, codex_bin=binary, sampling_limits=None, request_fits_context=None)
            return asyncio.run(qualification._probe_leg(legacy, *rest, before_compact))

        monkeypatch.setattr(qualification, "_native_leg", reference_leg)
    probe = probe_at(tmp_path)
    upstream, calls = FastAPI(), []

    def response_schema(body):
        return ((body.get("text") or {}).get("format") or {}).get("schema")

    @upstream.post("/v1/responses")
    async def respond(request: Request):
        body = await request.json()
        calls.append(body)
        index = len(calls)
        schema = response_schema(body)
        # MiniMax, MiMo and Kimi can emit final JSON before pending tools on continuation.
        premature_json = budget >= 9 and index in {5, 6, 7} and isinstance(schema, dict)
        tool_turn = index in {1, 2, 5, 6, 7} or 8 <= index < 8 + extra_reads
        if tool_turn and not premature_json:
            name = "execute_action" if index in (1, 6) else "task_evidence"
            item = fixture.function_call(
                index, fixture.tool_target(body["tools"], name, exact=True),
                json.dumps({"nonce": probe.nonce, "step": 1 if index < 6 else 2}),
            )
        else:
            item = fixture.message(index)
            if isinstance(schema, dict):
                item["content"][0]["text"] = json.dumps({"nonce": probe.nonce, "completed": True})
        return fixture.model_stream(
            index, item, body["model"],
            headers={"x-litellm-attempted-retries": "0", "x-litellm-attempted-fallbacks": "0"},
        )

    with LocalRuntimeServer(upstream) as server:
        bound = replace(
            route(max_output_tokens=maximum, max_model_calls=budget), base_url=server.url + "/v1"
        )
        settings = RuntimeSettings(
            route=bound,
            runtime_root=tmp_path,
            codex_bin=None if mode == "rust" else str(tmp_path / "retired-cli"),
            turn_timeout_seconds=30,
            qualification_file=tmp_path / "must-not-exist.json",
        )
        if budget == 6:
            with pytest.raises(
                qualification._QualificationError, match="runtime_probe_turn_failed"
            ):
                asyncio.run(qualification._run_probe(settings, "fixture-only-owner", probe))
            assert probe.error_code == "runtime_qualification_limit"
            assert len(calls) == budget
            assert qualification._checks(probe, bound)["multi_step_restart_continuation"] == "FAIL"
            assert not settings.qualification_file.exists()
            return
        asyncio.run(qualification._run_probe(settings, "fixture-only-owner", probe))
    assert qualification._checks(probe, bound) == dict.fromkeys(QUALIFICATION_CHECKS, "PASS")
    assert (
        probe.snapshot()["calls"]
        == [
            ("execute_action", "initial", 1, 1),
            ("task_evidence", "initial", 1, 1),
            ("task_evidence", "resumed", 1, 1),
            ("execute_action", "resumed", 2, 1),
            ("task_evidence", "resumed", 2, 1),
        ]
        + [("task_evidence", "resumed", 2, 1)] * extra_reads
    )
    tool_phase_calls = 8 + extra_reads
    assert len(calls) == tool_phase_calls + int(schema_expected)
    assert not any(map(response_schema, calls[4:7]))
    if not schema_expected:
        assert not any(map(response_schema, calls))
    else:
        schema_body = calls[tool_phase_calls]
        assert schema_body["tools"] == []
        assert response_schema(schema_body) == {
            "type": "object",
            "properties": {
                "nonce": {"type": "string", "enum": [probe.nonce]},
                "completed": {"type": "boolean"},
            },
            "required": ["nonce", "completed"],
            "additionalProperties": False,
        }
    assert all(body["max_output_tokens"] == min(maximum, 2048) for body in calls)
    assert probe.recovery["first_process_id"] != probe.recovery["second_process_id"]
    if mode != "cli":
        assert probe.recovery["thread_id"].startswith("xcagi-")
        assert calls[3]["tools"] == []
        assert calls[4]["input"][1]["content"][0]["text"] == "Fixture receipt verified."
        assert all(row["type"] == "message" for row in calls[4]["input"])
    else:
        assert not probe.recovery["thread_id"].startswith("xcagi-")
    assert not settings.qualification_file.exists()


def test_failed_cold_vision_keeps_same_route_available_for_text(tmp_path, monkeypatch):
    from app.application.agent_runtime.configuration import RuntimeSetupError, _qualified_settings
    from tests.fixtures.xiaox_http_runtime import _observe_capability_probe

    settings = replace(_settings(tmp_path, base_url="http://127.0.0.1:19112/v1"), codex_bin="retired-cli")
    original_probe = qualification._probe_vision
    probes = []

    async def base(*_args):
        probes.append("base")

    async def failed_vision(*_args):
        probes.append("vision")
        raise qualification._QualificationError("runtime_vision_evidence_missing")

    _mock_passing_probe(monkeypatch, base)
    monkeypatch.setattr(qualification, "_probe_vision", failed_vision)

    def assert_vision_unavailable():
        with pytest.raises(RuntimeSetupError) as failure:
            _qualified_settings(settings, owner_scope="fixture", evidence={"vision": True})
        assert failure.value.code == "runtime_vision_evidence_missing"

    assert_vision_unavailable()
    qualified, fresh = _qualified_settings(settings, owner_scope="fixture", evidence={})
    assert qualified.require_qualified() == settings.route and not fresh
    assert_vision_unavailable()
    assert qualified.qualification_capabilities()["vision"] == "UNKNOWN"
    assert probes == ["base", "vision"]

    certificate = settings.qualification_file
    original = certificate.read_bytes()
    receipt = json.loads(original)
    evidence = json.loads(Path(receipt["evidence_refs"][0]).read_text())
    assert receipt["runtime_transport"] == evidence["runtime_transport"] == NATIVE_TRANSPORT
    assert json.loads(certificate.with_name("setup-attempt.json").read_text())["state"] == "passed"
    vision_certificate = settings.vision_qualification_file()
    assert (
        json.loads(vision_certificate.with_name("setup-attempt.json").read_text())["state"]
        == "failed"
    )
    assert not vision_certificate.exists()
    provider = tmp_path / "vision-provider"
    provider.mkdir()
    with monkeypatch.context() as fixture:
        fixture.setattr(qualification, "_probe_vision", original_probe)
        observed = _observe_capability_probe(settings.route, provider, None, None, True)

    async def successful_vision(_app, _token, _route, probe):
        probes.append("vision")
        probe.models.append(observed)

    monkeypatch.setattr(qualification, "_probe_vision", successful_vision)
    _, fresh = _qualified_settings(
        settings, owner_scope="fixture", evidence={"vision": True}, retry=True
    )
    assert fresh and certificate.read_bytes() == original
    settings.require_vision()
    assert probes == ["base", "vision", "vision"]


@pytest.mark.parametrize("failure", ["deadline", "read_timeout", "connect"])
def test_dispatched_market_probe_keeps_original_receipt_on_uncertain_transport(
    tmp_path, monkeypatch, failure
):
    import time

    probe = probe_at(tmp_path)
    probe.network = {"scope": "host_model_egress", "denied_before_connect": True}
    probe.model_deadline = time.monotonic() + (0.03 if failure == "deadline" else 120)
    bound = route(
        gateway_kind="market",
        credential="fixture",
        route_token="fixture",
        config_revision="1",
        key_source="platform",
    )
    sent = []

    async def respond(request):
        sent.append(request)
        if failure == "deadline":
            await asyncio.sleep(1)
        if failure == "connect":
            raise httpx.ConnectError("fixture", request=request)
        raise httpx.ReadTimeout("fixture", request=request)

    response = _probe_request(monkeypatch, bound, probe, respond, isolated=True)
    assert response.status_code == 502
    assert len(sent) == 1  # Never retry a potentially billed POST.
    if failure != "deadline":
        assert sent[0].extensions["timeout"]["read"] > 60
    assert probe.error_code == (
        "runtime_model_probe_failed"
        if failure == "connect"
        else "runtime_qualification_receipt_pending"
    )
    assert probe.models[0].get("receipt_pending", False) is (failure != "connect")
    assert not probe.models[0]["completed"]
    assert len(probe.models[0]["request_id"]) == 32
