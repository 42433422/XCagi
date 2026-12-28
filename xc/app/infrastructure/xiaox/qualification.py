"""Bounded, isolated qualification through the production Xiaox/Responses stack.

Only the configuration lifecycle calls this runner. It never admits a business
run or creates a temporary PASS. MCP's official SDK owns the protocol; SQLite
is a disposable probe, with no production capability dispatcher attached.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response
from httpx_sse import EventSource
from xcagi_core import MAX_PROBE_CALLS, QualificationLedger, settle_child_cost

from app.build_identity import build_identity
from app.infrastructure.llm.response_completion import strict_json_loads
from app.infrastructure.xiaox import launcher
from app.infrastructure.xiaox.local_server import LocalRuntimeServer
from app.infrastructure.xiaox.policy import (
    CODEX_VERSION,
    NATIVE_TRANSPORT,
    QUALIFICATION_CHECKS,
    ModelRoute,
    RuntimePolicyError,
    RuntimeSettings,
    encode_vision_challenge,
    independent_gateway_url,
    qualification_host_identity,
    vision_observation_verified,
)
from app.infrastructure.xiaox.qualification_server import (
    probe_app as _probe_app,
)
from app.infrastructure.xiaox.qualification_server import (
    request_schema_probe,
)
from app.infrastructure.xiaox.transport import (
    XiaoxTransport,
    XiaoxTransportConfig,
    _write_private,
)
from app.utils.operational_errors import BOUNDARY_ERRORS

if TYPE_CHECKING:
    from app.infrastructure.billing.model_reservation import PlatformModelReceiptScope

_MAX_PROBE_CALLS = MAX_PROBE_CALLS


class ModelEgressDenied(httpx.RequestError):
    """Rejected before HTTPX opens a connection; contains no destination/secret."""


class IndependentModelTransport(httpx.AsyncBaseTransport):
    """Pin the host model egress, using HTTPX's maintained HTTP implementation.

    This is an application boundary, not an operating-system firewall. Xiaox
    itself receives only the private loopback model/MCP endpoints.
    """

    def __init__(self, route: ModelRoute) -> None:
        self._endpoint = httpx.URL(route.base_url + "/responses")
        # HTTPX retries TCP/TLS setup only, before any POST bytes can be sent.
        self._http = httpx.AsyncHTTPTransport(retries=1, trust_env=False)
        self.connections_attempted = 0
        self.denied = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            independent_gateway_url(str(request.url))
            allowed = request.url == self._endpoint and request.method == "POST"
        except RuntimePolicyError:
            allowed = False
        if not allowed:
            self.denied += 1
            raise ModelEgressDenied("Independent model egress denied", request=request)
        self.connections_attempted += 1
        return await self._http.handle_async_request(request)

    async def aclose(self) -> None:
        await self._http.aclose()


class _QualificationError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class _Probe:
    directory: Path
    nonce: str = field(default_factory=lambda: uuid.uuid4().hex)
    phase: str = "initial"
    models: list[dict[str, Any]] = field(default_factory=list)
    network: dict[str, Any] = field(default_factory=dict)
    recovery: dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    model_deadline: float | None = None

    @property
    def database(self) -> Path:
        return self.directory / "probe.sqlite3"

    ledger: QualificationLedger = field(init=False, repr=False)
    checked_snapshot: dict | None = field(default=None, init=False, repr=False)

    def initialize(self) -> None:
        self.ledger = QualificationLedger(self.database, self.nonce)
        if os.name != "nt":
            self.database.chmod(0o600)

    def invoke(self, name: str, arguments: dict) -> dict:
        step = arguments.get("step")
        if type(step) is not int or step not in (1, 2):
            step = 0
        nonce = arguments.get("nonce")
        accepted = self.ledger.invoke(
            name, self.phase, step, nonce if len(arguments) == 2 and isinstance(nonce, str) else None
        )
        return {
            "success": accepted,
            "nonce": self.nonce if accepted else "",
            "step": step if accepted else None,
            "committed" if name == "execute_action" else "verified": accepted,
        }

    def snapshot(self) -> dict:
        return self.ledger.snapshot().report()


def _probe_mcp_server(probe: _Probe):
    from mcp.server.lowlevel import Server
    from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

    async def list_tools(_ctx, _params):
        return ListToolsResult(
            tools=[
                Tool(
                    name=name,
                    description=description,
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "nonce": {"type": "string"},
                            "step": {"type": "integer", "enum": [1, 2]},
                        },
                        "required": ["nonce", "step"],
                        "additionalProperties": False,
                    },
                )
                for name, description in (
                    (
                        "execute_action",
                        "Commit the requested isolated qualification step exactly once. Committing "
                        "is not receipt verification; call task_evidence next before ending the turn.",
                    ),
                    (
                        "task_evidence",
                        "Read and verify the already committed qualification step receipt.",
                    ),
                )
            ]
        )

    async def call_tool(_ctx, params):
        result = await asyncio.to_thread(probe.invoke, params.name, params.arguments or {})
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result))],
            structured_content=result,
            is_error=not result["success"],
        )

    server = Server(
        "xcmax-isolated-qualification",
        version="1",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    return server


def _market_receipt(
    response: dict, route: ModelRoute | PlatformModelReceiptScope, request_id: str
) -> dict:
    proof = response.get("xcagi")
    if not isinstance(proof, dict) or any(
        proof.get(key) != value
        for key, value in {
            "schema": "xcmax.responses-billing.v1",
            "provider": route.provider_id,
            "model": route.model.removeprefix(route.provider_id + "/"),
            "key_source": route.key_source,
            "config_revision": route.config_revision,
            "client_request_id": request_id,
            "usage": response.get("usage"),
        }.items()
    ):
        raise _QualificationError("runtime_billing_evidence_missing")
    byok = route.key_source in {"byok", "user", "user_override"}
    if (
        proof.get("billing_status") != ("byok" if byok else "settled")
        or type(proof.get("billed")) is not bool
        or byok
        and proof.get("billed") is not False
        or not isinstance(proof.get("request_id"), str)
        or not proof["request_id"]
        or not byok
        and (not isinstance(proof.get("hold_no"), str) or not proof["hold_no"])
    ):
        raise _QualificationError("runtime_billing_evidence_missing")
    try:
        amount = Decimal(proof["charge_amount"])
        if (
            not amount.is_finite()
            or amount < 0
            or byok
            and amount != 0
            or amount > 0
            and proof.get("billed") is not True
        ):
            raise InvalidOperation
    except (KeyError, ValueError, TypeError, InvalidOperation):
        raise _QualificationError("runtime_billing_evidence_missing") from None
    return {key: proof.get(key) for key in ("request_id", "hold_no", "billing_status", "billed")}


async def _forward_model(request: Request, route: ModelRoute, probe: _Probe) -> Response:
    # Deferred import lets the production gateway reuse IndependentModelTransport.
    from app.infrastructure.xiaox.model_gateway import (
        _prepare_body,
        _validate_model_output,
        _validate_output_item,
        response_usage,
    )

    raw = await request.body()
    if len(raw) > route.max_request_bytes or len(probe.models) >= min(route.max_model_calls, 12):
        raise _QualificationError("runtime_qualification_limit")
    payload = strict_json_loads(raw)
    if isinstance(payload, dict):
        # Qualification calls reserve only a bounded response.
        payload["max_output_tokens"] = min(
            route.max_output_tokens, 128 if probe.phase == "vision" else 2048
        )
    body = _prepare_body(payload, route)
    if body.get("stream") is not True:
        raise _QualificationError("runtime_stream_evidence_missing")
    request_id = uuid.uuid4().hex
    observation: dict[str, Any] = {
        "request_id": request_id,
        "phase": probe.phase,
        "completed": False,
    }
    request.state.model_observation = observation
    probe.models.append(observation)
    timeout = 60.0 if probe.model_deadline is None else probe.model_deadline - time.monotonic()
    if timeout <= 0:
        raise _QualificationError("runtime_qualification_limit")
    transport = IndependentModelTransport(route)
    async with (
        asyncio.timeout(timeout),
        httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(timeout, connect=min(15, timeout)),
        ) as client,
    ):
        if not probe.network:
            # Exercise the exact outbound transport before spending model tokens.
            # No authentication or user data accompanies this negative control.
            try:
                await client.post("https://api.openai.com/v1/responses", json={})
            except ModelEgressDenied:
                if transport.denied == 1 and transport.connections_attempted == 0:
                    probe.network = {"scope": "host_model_egress", "denied_before_connect": True}
            if not probe.network:
                raise _QualificationError("runtime_network_denial_unverified")
        observation["request_dispatched"] = True
        async with client.stream(
            "POST",
            route.base_url + "/responses",
            json=body,
            headers={"Accept": "text/event-stream", **route.headers(request_id)},
        ) as upstream:
            observation["gateway_http_status"] = upstream.status_code
            if route.gateway_kind == "market" and upstream.status_code == 409:
                observation["receipt_pending"] = True
                raise _QualificationError("runtime_qualification_receipt_pending")
            if route.gateway_kind == "market" and upstream.status_code in {403, 429}:
                async with asyncio.timeout(3):
                    raw_error = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        raw_error.extend(chunk)
                        if len(raw_error) > 4096:
                            break
                try:
                    detail = strict_json_loads(raw_error).get("detail")
                except (ValueError, AttributeError):
                    detail = None
                if (
                    isinstance(detail, dict)
                    and upstream.status_code == 429
                    and detail.get("code") == "CODEX_UPSTREAM_QUOTA_EXHAUSTED"
                ):
                    raise _QualificationError("runtime_model_quota_exhausted")
                if (
                    isinstance(detail, dict)
                    and upstream.status_code == 403
                    and detail.get("code") == "CODEX_UPSTREAM_ACCOUNT_OVERDUE"
                    and detail.get("retry_safe") is True
                ):
                    raise _QualificationError("runtime_model_account_overdue")
            upstream.raise_for_status()
            names = ("x-litellm-attempted-retries", "x-litellm-attempted-fallbacks")
            if (route.gateway_kind != "market" or route.provider_id == "litellm") and any(
                upstream.headers.get_list(name) != ["0"] for name in names
            ):
                raise _QualificationError("runtime_upstream_attempts_unverified")
            if route.gateway_kind == "market" and (
                upstream.headers.get_list("x-xcmax-upstream-attempts") != ["1"]
                or upstream.headers.get_list("x-xcmax-upstream-fallbacks") != ["0"]
            ):
                raise _QualificationError("runtime_upstream_attempts_unverified")
            observation["single_attempt"] = True
            output, size, deltas, events_seen, terminal = [], 0, 0, 0, None
            async for event in EventSource(upstream).aiter_sse():
                if event.data == "[DONE]":
                    continue
                value = strict_json_loads(event.data)
                if not isinstance(value, dict) or terminal is not None:
                    raise _QualificationError("runtime_stream_evidence_missing")
                events_seen += 1
                response = value.get("response")
                if isinstance(response, dict):
                    if (
                        response.get("model") != route.response_model
                        or response.get("fallback_used")
                        or response.get("_fallback_used")
                    ):
                        raise _QualificationError("runtime_model_identity_mismatch")
                    observation["model"] = response["model"]
                if "item" in value:
                    _validate_output_item(value["item"])
                kind = value.get("type", "")
                if kind.endswith(".delta"):
                    deltas += 1
                if kind in {"response.failed", "response.incomplete", "error"}:
                    raise _QualificationError("runtime_model_response_failed")
                if kind == "response.completed":
                    if not isinstance(response, dict) or response.get("status") != "completed":
                        raise _QualificationError("runtime_stream_evidence_missing")
                    _validate_model_output(response)
                    usage = response_usage(
                        response if response.get("usage") is not None else value
                    )
                    if usage is None:
                        raise _QualificationError("runtime_usage_evidence_missing")
                    terminal = response
                    observation["usage"] = usage
                    observation["response_id"] = response.get("id")
                    text_format = (payload.get("text") or {}).get("format") or {}
                    if isinstance(text_format.get("schema"), dict):
                        observation["output_schema"] = text_format["schema"]
                        observation["schema_response"] = response
                    if probe.phase == "vision":
                        observation["vision_response"] = response
                    if route.gateway_kind == "market":
                        observation["billing"] = _market_receipt(response, route, request_id)
                line = "data: " + json.dumps(value, ensure_ascii=False) + "\n\n"
                size += len(line.encode())
                if size > 8_388_608:
                    raise _QualificationError("runtime_qualification_limit")
                output.append(line)
            if terminal is None or events_seen < 1:
                raise _QualificationError("runtime_stream_evidence_missing")
            observation.update(completed=True, stream_deltas=deltas, stream_events=events_seen)
    # Never release a proposed tool before exact identity, usage and (on the
    # market route) durable settlement have been observed at the end of the SSE.
    return Response("".join(output), media_type="text/event-stream")


async def _probe_vision(app: FastAPI, token: str, route: ModelRoute, probe: _Probe) -> None:
    encoded = encode_vision_challenge()
    before, phase = len(probe.models), probe.phase
    probe.phase = "vision"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            result = await client.post(
                "/v1/responses",
                headers={"Authorization": "Bearer " + token},
                json={
                    "model": route.model,
                    "stream": True,
                    "input": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": (
                                        "Read all 12 cell colors from left to right, row by row. "
                                        "Choose red, green, blue, yellow, black, or white for each cell. "
                                        "Return just their English names separated by spaces."
                                    ),
                                },
                                {
                                    "type": "input_image",
                                    "image_url": "data:image/png;base64," + encoded,
                                },
                            ],
                        }
                    ],
                },
            )
    finally:
        probe.phase = phase
    if result.status_code != 200 or len(probe.models) != before + 1:
        raise _QualificationError("runtime_vision_probe_failed")
    observed = probe.models[before]
    observed["vision_image"] = encoded
    if not vision_observation_verified(observed, route):
        raise _QualificationError("runtime_vision_evidence_missing")


async def _completed_turn(runtime: XiaoxTransport, text: str) -> None:
    completed = False
    async for event in runtime.stream_turn(text):
        if event["method"] == "turn/completed":
            completed = event["payload"].get("turn", {}).get("status") == "completed"
    if not completed:
        raise _QualificationError("runtime_probe_turn_failed")


def verify_installation() -> None:
    """Check the default executor without starting or loading a CLI."""
    from xcagi_core import CODEX_PROTOCOL_VERSION, Sampling

    if CODEX_PROTOCOL_VERSION != CODEX_VERSION or not callable(Sampling.compact_result):
        raise _QualificationError("runtime_qualification_unavailable")


async def _probe_leg(config, instructions, text, thread_id, before_compact):
    async with XiaoxTransport(config) as runtime:
        if thread_id:
            current = await runtime.resume_thread(thread_id, developer_instructions=instructions)
        else:
            current = await runtime.start_thread(developer_instructions=instructions)
        pid = runtime.process_id
        await _completed_turn(runtime, text)
        compact = None
        if not thread_id:
            before_compact()
            compact = await runtime.compact_thread()
        return current, pid, compact


def _native_worker(channel, args):
    # Spawn inherits the host environment. Drop it in the child before running
    # any probe I/O. Only the parent calls the upstream model and owns billing.
    config = args[0]
    isolated = launcher.runtime_environment({
        "state_dir": config.runtime_root, "binary": sys.executable,
        "provider_token": config.provider_token, "mcp_token": config.mcp_token,
    })
    os.environ.clear()
    os.environ.update(isolated)

    def before_compact():
        channel.send_bytes(b"verified")
        if channel.recv_bytes(16) != b"compact":
            raise _QualificationError("runtime_probe_turn_failed")

    with channel:
        try:
            result = asyncio.run(_probe_leg(*args, before_compact))
        except BOUNDARY_ERRORS:
            channel.send_bytes(b"failed")
            return
        channel.send_bytes(json.dumps(result).encode())


def _native_leg(args, before_compact):
    import multiprocessing

    context = multiprocessing.get_context("spawn")
    timeout = args[0].turn_timeout_seconds
    host, child = context.Pipe()
    worker = context.Process(target=_native_worker, args=(child, args))
    failure = _QualificationError("runtime_probe_turn_failed")
    with host, child:
        worker.start()
        child.close()
        try:
            def receive():
                if not host.poll(timeout):
                    raise failure
                return host.recv_bytes(8192)

            if not args[3]:
                if receive() != b"verified":
                    raise failure
                before_compact()
                host.send_bytes(b"compact")
            packet = receive()
            if packet == b"failed":
                raise failure
            thread, pid, compact = strict_json_loads(packet)
            worker.join(timeout)
            if worker.exitcode != 0 or pid != worker.pid:
                raise failure
            return thread, pid, compact
        except (EOFError, OSError, ValueError) as exc:
            raise failure from exc
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join()
            worker.close()


async def _run_probe(settings: RuntimeSettings, owner_scope: str, probe: _Probe) -> None:
    route = settings.route
    assert route is not None and settings.runtime_root is not None
    model_token, mcp_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    app = _probe_app(route, probe, model_token, mcp_token)
    with LocalRuntimeServer(app) as server:
        config = XiaoxTransportConfig(
            runtime_root=probe.directory,
            scope_id="qualification:" + owner_scope,
            model=route.model,
            provider_url=server.url + "/v1",
            provider_token=model_token,
            mcp_url=server.url + "/mcp",
            mcp_token=mcp_token,
            context_window=route.context_window,
            mcp_tools=("execute_action", "task_evidence"),
            codex_bin=settings.codex_bin,
            sampling_limits=(route.max_request_bytes, min(route.max_model_calls, 12))
            if settings.runtime_transport == NATIVE_TRANSPORT else None,
            turn_timeout_seconds=settings.turn_timeout_seconds,
        )
        instructions = (
            "You are checking an isolated runtime. Only the two qualification MCP tools are "
            "available. Never request other tools. Follow the supplied probe steps exactly."
        )
        def before_compact():
            if reason := probe.ledger.snapshot().compaction_error():
                raise _QualificationError(reason)
            probe.phase = "compact"
            probe.model_deadline = time.monotonic() + settings.turn_timeout_seconds

        async def leg(policy, text, thread=None):
            probe.model_deadline = time.monotonic() + settings.turn_timeout_seconds
            args = config, policy, text, thread
            if config.sampling_limits:
                return await asyncio.to_thread(_native_leg, args, before_compact)
            return await _probe_leg(*args, before_compact)

        thread_id, first_pid, compact = await leg(
            instructions,
            f"This task has two dependent steps using nonce {probe.nonce}. "
            "In this turn, call execute_action exactly once with step 1, then call "
            "task_evidence with the same nonce and step 1 in this same turn. execute_action "
            "only commits a row and does not verify a receipt; never end the turn until "
            "task_evidence has returned. Step 2 must wait for the next turn. "
            "Do not repeat execute_action for step 1.",
        )
        probe.phase = "resumed"
        resumed_id, second_pid, _ = await leg(
            instructions + " The restart checkpoint is now complete. Step 2 is pending. "
            "Only fresh tool results in the current turn count toward verification. "
            "Ignore stale handoff summary ordering; follow the current user steps.",
            f"Step 2 with nonce {probe.nonce}. Your first action must be a tool call, not text. "
            "Call these tools in exact order now (ignore stale summary order):\n"
            "1. task_evidence(step=1, nonce) to read fresh proof. Never call execute_action(1).\n"
            "2. execute_action(step=2, nonce) once after verified step 1.\n"
            "3. task_evidence(step=2, nonce) after commit. Write plain text only after these.",
            thread_id,
        )
        probe.recovery = {
            "thread_id": thread_id,
            "resumed_thread_id": resumed_id,
            "compaction": compact,
            "first_process_id": first_pid,
            "second_process_id": second_pid,
        }
        if len(probe.models) < min(route.max_model_calls, 12) and probe.ledger.snapshot().ready_for_schema():
            schema_ok = await request_schema_probe(
                app,
                model_token,
                route,
                probe,
                {
                    "type": "object",
                    "properties": {
                        "nonce": {"type": "string", "enum": [probe.nonce]},
                        "completed": {"type": "boolean"},
                    },
                    "required": ["nonce", "completed"],
                    "additionalProperties": False,
                },
            )
            if not schema_ok:
                raise _QualificationError("runtime_schema_probe_failed")


def _checks(probe: _Probe, route: ModelRoute) -> dict[str, str]:
    try:
        proof = probe.ledger.snapshot()
    except OSError:
        # Never recreate a missing ledger or authorize replay of a paid request.
        probe.checked_snapshot = {"calls_complete": False, "read_error": True}
        probe.error_code = probe.error_code or "runtime_probe_receipt_missing"
        return dict.fromkeys(QUALIFICATION_CHECKS, "FAIL")
    probe.checked_snapshot = proof.report()
    return proof.checks(route.response_model, json.dumps((probe.models, probe.network, probe.recovery)))


def qualify_runtime(
    settings: RuntimeSettings, *, owner_scope: str, upstream_evidence: dict | None = None
) -> dict[str, Any]:
    """Run once under the setup service's account/route lock; never auto-retry.

    Upstream metadata describes the expected route; declarations in that dict
    cannot substitute for observed stream, model, billing or network evidence.
    Only a fully successful run publishes an admissible qualification receipt.
    """
    route, root, destination = settings.route, settings.runtime_root, settings.qualification_file
    vision = (upstream_evidence or {}).get("vision") is True
    result: dict[str, Any] = {
        "ok": False,
        "checks": dict.fromkeys(QUALIFICATION_CHECKS, "FAIL"),
        "evidence_refs": [],
        "route_identity": route.identity if route else "",
        "error_code": "runtime_qualification_failed",
        "message": "运行环境资格验证未通过，请检查模型配置与验收证据后重试。",
    }
    probe = None
    host_identity: dict[str, str] = {}
    try:
        if (
            not owner_scope
            or route is None
            or root is None
            or destination is None
            or not root.is_absolute()
            or not destination.is_absolute()
            or root.is_symlink()
            or destination.is_symlink()
            or not destination.resolve().is_relative_to(root.resolve())
        ):
            raise _QualificationError("runtime_qualification_config_invalid")
        host_identity = qualification_host_identity()
        if settings.runtime_transport == NATIVE_TRANSPORT:
            verify_installation()
        else:
            launcher.verify_installation()
        if vision:
            _, base_evidence = settings._qualified_evidence()
            result["checks"] = base_evidence[0]["checks"]
            destination = settings.vision_qualification_file()
            if destination.parent.is_symlink() or destination.is_symlink():
                raise _QualificationError("runtime_qualification_config_invalid")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory = destination.parent / ("attempt-" + uuid.uuid4().hex[:16])
        directory.mkdir(mode=0o700)
        candidate = _Probe(directory)
        candidate.initialize()
        probe = candidate
        if vision:
            token = secrets.token_urlsafe(32)
            app = _probe_app(route, probe, token, secrets.token_urlsafe(32))
            asyncio.run(_probe_vision(app, token, route, probe))
        else:
            owner_hash = hashlib.sha256(owner_scope.encode()).hexdigest()
            asyncio.run(_run_probe(settings, owner_hash, probe))
            result["checks"] = _checks(probe, route)
        if qualification_host_identity() != host_identity:
            raise _QualificationError("runtime_host_changed")
        if any(status != "PASS" for status in result["checks"].values()):
            raise _QualificationError("runtime_qualification_evidence_missing")
        result.update(ok=True, message="独立模型与本地执行器资格验证已通过。")
        result.pop("error_code")
    except BOUNDARY_ERRORS as exc:
        if probe is not None and not vision and probe.checked_snapshot is None:
            assert route is not None
            result["checks"] = _checks(probe, route)
        result["error_code"] = (
            probe.error_code
            if probe is not None and probe.error_code
            else exc.code
            if isinstance(exc, _QualificationError)
            else "runtime_qualification_unavailable"
        )
    if probe is not None:
        assert route is not None and destination is not None
        if probe.error_code == "runtime_qualification_receipt_pending":
            result["pending_request_id"] = next(
                item["request_id"] for item in reversed(probe.models) if item.get("receipt_pending")
            )
        evidence = {
            "schema": "xcmax.runtime-qualification-evidence.v1",
            "scenario": "vision_grid" if vision else "two_step_compaction_restart_continuation",
            "created_at": datetime.now(UTC).isoformat(),
            "host_build": build_identity(),
            "codex_version": CODEX_VERSION,
            "runtime_transport": settings.runtime_transport,
            "host_identity": host_identity,
            "route_identity": route.identity,
            "route": route.runtime_identity(),
            "limits": {
                "model_calls": min(route.max_model_calls, 12),
                "max_output_tokens": min(route.max_output_tokens, 2048),
            },
            "ok": result["ok"],
            "checks": result["checks"],
            "models": probe.models,
            "network": probe.network,
            "recovery": probe.recovery,
            "probe": probe.checked_snapshot or probe.snapshot(),
            "error_code": result.get("error_code"),
        }
        evidence_path = probe.directory / "evidence.json"
        evidence_text = json.dumps(evidence, ensure_ascii=False, indent=2)
        _write_private(evidence_path, evidence_text)
        result["evidence_refs"] = [str(evidence_path)]
        if result["ok"]:
            _write_private(
                destination,
                json.dumps(
                    {
                        "schema": "xcmax.runtime-qualification.v1",
                        "model_kind": "real",
                        "codex_version": CODEX_VERSION,
                        "runtime_transport": settings.runtime_transport,
                        "host_identity": host_identity,
                        "route_identity": route.identity,
                        "checks": result["checks"],
                        "evidence_refs": result["evidence_refs"],
                        "evidence_sha256": {
                            str(evidence_path): hashlib.sha256(evidence_text.encode()).hexdigest()
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
    # A missing probe proves the preflight stopped before any upstream call.
    # Once a probe starts, even a lost response must never trigger silent retries.
    result["model_attempted"] = probe is not None
    return result


def apply_record_call(
    store: Any,
    run: Any,
    metadata: dict[str, Any],
    call_id: str,
    *,
    child_run_id: str = "",
    receipt: dict[str, Any] | None = None,
    observed_aliases: list[str] | None = None,
) -> None:
    import copy

    from xcagi_core import accept_call_receipt

    from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingError
    from app.infrastructure.xiaox.lifecycle import fold_runtime_time
    from app.infrastructure.xiaox.receipts import read_call_receipt

    if observed_aliases is None:
        store._validate_goal(run, metadata)
    call = metadata.get("calls", {}).get(call_id)
    if call is None:
        raise XiaoxBindingError("call_missing", "调用未持久登记")

    def read_original(original):
        return read_call_receipt(store, XiaoxBinding(run), original)

    read = read_original if observed_aliases is None else None
    accepted = accept_call_receipt(call, child_run_id, receipt, read, XiaoxBindingError)
    if receipt is not None:
        if accepted is None:
            return
        receipt = accepted
        # Batch observations are private to a single refresh. External callers
        # retain their inputs, and aliases below still receive separate copies.
        call["receipt"] = copy.deepcopy(receipt) if observed_aliases is None else receipt
        call["state"] = str(receipt.get("status") or "unknown")
        if not settle_child_cost(run.metadata, call, receipt):
            raise XiaoxBindingError("evidence_mismatch", "业务任务计费回执无效")
        if call["state"] == "unknown":
            run.metadata["non_retryable"] = True
            run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    aliases = observed_aliases
    if aliases is None:
        aliases = [
            key
            for key, row in metadata["calls"].items()
            if row["child_task_id"] == call["child_task_id"]
        ]
    for key in aliases:
        if key != call_id:
            metadata["calls"][key] = copy.deepcopy(call)
    if observed_aliases is None:
        fold_runtime_time(store.repository, run, metadata)
