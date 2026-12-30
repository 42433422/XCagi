"""Exercise Xiaox stdio against a deterministic app-server peer without a model."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import aclosing, asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from xcagi_core import Sampling, TurnItems

from app.infrastructure.xiaox import XiaoxTransport, XiaoxTransportConfig, XiaoxTransportError
from app.infrastructure.xiaox.launcher import launch_arguments, runtime_environment
from tests.fixtures.xiaox_posix_runtime import fake_runtime as fake_runtime


@pytest.mark.parametrize("closed", [True, False])
def test_reader_only_routes_frames_from_live_processes(tmp_path, caplog, closed):
    from app.infrastructure.xiaox import transport

    # A real peer sends a malformed line after reading the host notification.
    client = SimpleNamespace()
    client._router, client._proc = transport.RuntimeRouter.start(
        [sys.executable, "-c", "import sys; sys.stdin.readline(); print('malformed')"], tmp_path
    )
    _, waiter = client._router.reserve("turn/start")
    try:
        if closed:
            client._router.close()
        else:
            client._router.initialized()
        with pytest.raises(ConnectionError):
            waiter.receive()
    finally:
        transport._close_runtime_client(client)
    assert ("Runtime reader stopped" in caplog.text) is (not closed)


@pytest.fixture
def config(tmp_path: Path) -> XiaoxTransportConfig:
    return XiaoxTransportConfig(
        runtime_root=tmp_path / "runtime",
        scope_id="tenant:u:run",
        model="private-model",
        provider_url="http://127.0.0.1:19101/v1",
        provider_token="scoped-model-token",
        mcp_url="http://127.0.0.1:19102/api/agent-runtime/xiaox/mcp",
        mcp_token="scoped-mcp-token",
        context_window=32768,
        auto_compact_token_limit=24000,
        timeout_seconds=3,
    )


def _messages(log: Path):
    return list(map(json.loads, log.read_text().splitlines()))


def _methods(log: Path):
    return [row.get("method") for row in _messages(log)]


@asynccontextmanager
async def _started(config, peer, **options):
    binary, log = peer
    async with XiaoxTransport(replace(config, codex_bin=str(binary), **options)) as runtime:
        await runtime.start_thread()
        yield runtime, log


async def _collect_turn(runtime, text, **options):
    return [event async for event in runtime.stream_turn(text, **options)]


@contextmanager
def _unknown(*codes):
    with pytest.raises(XiaoxTransportError) as caught:
        yield
    assert caught.value.code in codes
    assert caught.value.outcome_unknown is True


def _intercept(monkeypatch, runtime, method, mutate):
    """Alter one decoded reply kind, or skip it by reading the next frame."""
    original = runtime._call

    async def receive(fn, *args, **kwargs):
        result = await original(fn, *args, **kwargs)
        if fn.__name__ == "next_notification":
            if result["method"] == method:
                if mutate is None:
                    return await original(fn, *args, **kwargs)
                return {**result, "params": mutate(result["params"])}
        elif fn.__name__ == method or (fn.__name__ == "request" and args[0] == method):
            return mutate(result)
        return result

    monkeypatch.setattr(runtime, "_call", receive)


def _turn_deadlines(monkeypatch, config):
    timeout, deadlines = asyncio.timeout, []

    def observe(delay):
        deadline = timeout(delay)
        if delay == config.turn_timeout_seconds:
            deadlines.append(deadline)
        return deadline

    monkeypatch.setattr(asyncio, "timeout", observe)
    return deadlines


def test_native_policy_quotes_model_and_limits_the_probe_surface(config):
    import tomllib

    assert config.mcp_tools == (
        "assess_task", "capability_search", "capability_describe", "execute_action", "execute_read",
        "task_evidence", "task_plan_read", "task_plan_revise", "task_recovery_context",
        "evaluate_task_plans", "propose_task_strategies", "revise_task_plan", "request_input",
    )
    tools = ("execute_action", "task_evidence")
    model = '模型🧭"\n[features]\nshell_tool=true\n#\x7f'
    runtime = XiaoxTransport(replace(config, model=model, mcp_tools=tools, auto_compact_token_limit=None))
    runtime._prepare()
    policy = tomllib.loads((runtime.runtime_dir / "config.toml").read_text())
    assert policy["model"] == model and "model_auto_compact_token_limit" not in policy
    assert not policy["features"]["shell_tool"]
    bridge = policy["mcp_servers"]["xcmax"]
    assert tuple(bridge["enabled_tools"]) == tuple(bridge["tools"]) == tools


def test_environment_and_configuration_do_not_inherit_host_authority(config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "host-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "host-secret")
    monkeypatch.setenv("HTTP_PROXY", "http://untrusted-proxy")
    monkeypatch.setenv("NO_PROXY", "host.example")
    monkeypatch.setenv("no_proxy", "host.example")
    monkeypatch.setenv("CODEX_HOME", "/host/config-with-mcp")
    transport = XiaoxTransport(config)
    transport._prepare()
    import tomllib

    config_file = transport.runtime_dir / "config.toml"
    settings = tomllib.loads(config_file.read_text())
    assert settings["tool_output_token_limit"] == 4096
    assert settings["project_doc_max_bytes"] == 0
    disabled = {
        "shell_tool", "plugins", "memories", "api_key_model_discovery", "api_key_cyber_access_programs",
        "goals", "view_image", "browser_use", "computer_use", "image_generation", "code_mode",
        "remote_plugin", "hooks", "multi_agent_v2", "default_mode_request_user_input", "memory_tool",
        "shell_snapshot", "unified_exec", "apply_patch_freeform", "tool_search", "skill_search",
    }
    for feature in disabled:
        assert settings["features"][feature] is False
    assert settings["features"]["skip_host_skill_discovery"] is True
    assert settings["agents"]["enabled"] is False
    assert "multi_agent" not in settings["features"]
    assert settings["tools"]["experimental_request_user_input"]["enabled"] is False
    assert settings["tools"]["update_plan"]["enabled"] is True
    assert settings["web_search"] == "disabled"
    assert list(settings["mcp_servers"]) == ["xcmax"]
    server = settings["mcp_servers"]["xcmax"]
    assert server["default_tools_approval_mode"] == "prompt"
    assert server["tools"] == {name: {"approval_mode": "approve"} for name in config.mcp_tools}
    provider = settings["model_providers"]["xcmax_gateway"]
    assert provider["requires_openai_auth"] is False
    assert provider["capabilities"]["remote_compaction"] == "unsupported"
    assert provider["request_max_retries"] == provider["stream_max_retries"] == 0
    env = runtime_environment(
        {
            "state_dir": str(transport.runtime_dir),
            "binary": "/managed/bin/xiaox",
            "provider_token": config.provider_token,
            "mcp_token": config.mcp_token,
        }
    )
    assert not (
        {"OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "HTTP_PROXY", "PYTHONPATH"} & env.keys()
    )
    assert env["CODEX_HOME"] == str(transport.runtime_dir)
    assert env["NO_PROXY"] == env["no_proxy"] == "127.0.0.1,localhost,::1"
    assert os.environ["NO_PROXY"] == os.environ["no_proxy"] == "host.example"
    assert os.environ["CODEX_HOME"] == "/host/config-with-mcp"
    assert "scoped-model-token" not in config_file.read_text()
    assert "scoped-mcp-token" not in repr(config)
    if os.name != "nt":
        assert config_file.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"provider_url": "https://api.openai.com/v1"},
        {"provider_url": "http://localhost:8000/v1"},
        {"mcp_url": "http://untrusted.example/mcp"},
        {"mcp_url": "https://user:secret@example.com/mcp"},
        {"mcp_tools": ("api_call",)},
        {"mcp_tools": ("execute_action", "execute_action")},
        {"context_window": 0},
        {"context_window": True},
        {"auto_compact_token_limit": 32768},
        {"auto_compact_token_limit": 0},
        {"scope_id": ""},
    ],
)
def test_invalid_configuration_fails_before_launch(config, overrides):
    with pytest.raises(ValueError):
        replace(config, **overrides)


def test_frozen_launcher_reenters_backend_without_starting_the_server(monkeypatch, tmp_path):
    from app.infrastructure.xiaox import launcher
    from XCAGI import run_fastapi

    plan = tmp_path / "launch.json"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    arguments = launch_arguments(plan)
    assert arguments == (sys.executable, "--xcagi-xiaox-launch", str(plan))
    launched = []
    monkeypatch.setattr(launcher, "main", lambda path: launched.append(path))

    def forbidden(*_args):
        raise AssertionError("Xiaox subprocess initialized the application server")

    monkeypatch.setattr(run_fastapi, "_apply_desktop_bootstrap", forbidden)
    monkeypatch.setattr(run_fastapi, "_apply_no_console_child_defaults", forbidden)
    monkeypatch.setattr("app.utils.deployment.load_project_dotenv", forbidden)
    run_fastapi.main(list(arguments[1:]))
    assert launched == [str(plan)]


async def test_native_resume_checks_binding_and_returned_identity(config, fake_runtime, monkeypatch):
    from app.infrastructure.xiaox import transport

    monkeypatch.setattr(transport, "launch_arguments", lambda _: pytest.fail("Python launcher invoked"))
    binary, log = fake_runtime
    settings = replace(config, codex_bin=str(binary))
    async with XiaoxTransport(settings) as runtime:
        original = await runtime.start_thread()
        path = runtime.runtime_dir / "binding.json"
        binding = path.read_bytes()
    binary.write_text(binary.read_text().replace('"id":"thread-1"', '"id":"foreign"'))
    async with XiaoxTransport(settings) as runtime:
        with pytest.raises(XiaoxTransportError, match="must be resumed"):
            await runtime.start_thread()
        path.write_text(json.dumps({**json.loads(binding), "scope": "different"}))
        with pytest.raises(XiaoxTransportError, match="not bound"):
            await runtime.resume_thread(original)
        path.write_bytes(binding)
        with pytest.raises(XiaoxTransportError, match="different thread"):
            await runtime.resume_thread(original)
        assert not runtime.thread_id and path.read_bytes() == binding
    assert _methods(log).count("thread/resume") == 1
    assert "turn/start" not in _methods(log)


async def test_pinned_cli_stream_resume_and_denied_approval(config, fake_runtime, monkeypatch):
    binary, log = fake_runtime
    monkeypatch.setenv("XCMAX_TEST_HOST_SECRET", "do-not-inherit")
    config = replace(config, codex_bin=str(binary))
    async with XiaoxTransport(config) as runtime:
        thread_id = await runtime.start_thread(
            developer_instructions="Only authorized tools",
            history=[
                {"role": "user", "content": "prior user preference"},
                {"role": "assistant", "content": "previous published reply"},
                {"role": "tool", "content": "prior tool authority is not carried"},
            ],
        )
        events = await _collect_turn(runtime, "approval")
        assert events[-1]["payload"]["turn"]["status"] == "completed"
        assert not (runtime.runtime_dir / "launch.json").exists()
    async with XiaoxTransport(config) as runtime:
        assert await runtime.resume_thread(thread_id) == thread_id
        events = await _collect_turn(runtime, "failure")
        assert events[-1]["payload"]["turn"]["status"] == "failed"
        assert (
            next(e for e in events if e["method"] == "item/completed")["item_id"] == "message-1"
        )
    async with XiaoxTransport(config) as runtime:
        with pytest.raises(XiaoxTransportError, match="not bound"):
            await runtime.resume_thread("another-thread")
    messages = _messages(log)
    resumes = [message for message in messages if message.get("method") == "thread/resume"]
    assert resumes and all("developerInstructions" not in row["params"] for row in resumes)
    assert all(
        "XCMAX_TEST_HOST_SECRET" not in m["runtime_env"] for m in messages if "runtime_env" in m
    )
    assert next(m for m in messages if m.get("id") == "approval-1")["result"] == {
        "decision": "decline"
    }
    methods = [row.get("method") for row in messages]
    assert methods.count("initialize") == methods.count("initialized") == 3
    assert methods.index("initialize") < methods.index("initialized") < methods.index("thread/start")
    assert methods.count("thread/start") == 1
    (inject,) = (row for row in messages if row.get("method") == "thread/inject_items")
    assert (
        methods.index("thread/start")
        < methods.index("thread/inject_items")
        < methods.index("turn/start")
    )
    assert inject["params"] == {
        "threadId": "thread-1",
        "items": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "prior user preference"}],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "previous published reply"}],
            },
        ],
    }
    assert all(
        m["params"]["capabilities"]["experimentalApi"] is False
        and m["params"]["capabilities"]["optOutNotificationMethods"] == ["thread/tokenUsage/updated"]
        for m in messages
        if m.get("method") == "initialize"
    )


@pytest.mark.parametrize("structured", [False, True])
async def test_goal_feedback_is_tool_output_not_user_input(config, fake_runtime, structured):
    schema = {
        "type": "object", "required": ["tool_id", "action", "params"],
        "properties": {"tool_id": {"type": "string"}},
    } if structured else None
    task, feedback = ("Plan the inventory", "Submit one action") if structured else ("Revise the email", "Keep English")
    async with _started(config, fake_runtime) as (runtime, log):
        await _collect_turn(runtime, task, output_schema=schema)
        await _collect_turn(runtime, None, goal_feedback=feedback, output_schema=schema)
    first, retry = [m["params"] for m in _messages(log) if m.get("method") == "turn/start"]
    assert first["threadId"] == retry["threadId"]
    assert first["input"][0]["text"] == task and "toolOutput" not in first
    assert first.get("outputSchema") == retry.get("outputSchema") == schema
    assert retry["input"] == []
    assert retry["toolOutput"] == {"name": "verify_runtime_goal", "output": feedback, "retain": False}


async def test_interruption_is_a_terminal_event_not_business_success(config, fake_runtime):
    async with _started(config, fake_runtime) as (runtime, _):
        events = []
        async for event in runtime.stream_turn("wait"):
            events.append(event)
            if event["method"] == "turn/started":
                await runtime.interrupt()
        assert events[-1]["payload"]["turn"]["status"] == "interrupted"


async def test_disconnect_never_replays_turn(config, fake_runtime):
    async with _started(config, fake_runtime) as (runtime, log):
        with _unknown("xiaox_connection_lost"):
            await _collect_turn(runtime, "disconnect")
    assert _methods(log).count("turn/start") == 1


@pytest.mark.parametrize("ending", ["stop_iteration", "eof_error", "none"])
@pytest.mark.parametrize("readback", [False, True])
async def test_notification_eof_exits_without_replaying_turn(
    config, fake_runtime, monkeypatch, ending, readback
):
    def exhausted(_client, *_args, **_kwargs):
        if ending == "stop_iteration":
            raise StopIteration
        if ending == "eof_error":
            raise EOFError
        return None
    async with _started(config, fake_runtime) as (runtime, log):
        monkeypatch.setattr(type(runtime._client), "next_notification", exhausted)
        if not readback:
            monkeypatch.setattr(runtime, "_read_terminal_turn", AsyncMock(return_value=None))

        pending = _collect_turn(runtime, "wait")
        if readback:
            events = await asyncio.wait_for(pending, timeout=5)
            assert [event["method"] for event in events] == ["turn/started", "turn/completed"]
            assert events[-1]["observation_source"] == "native_snapshot"
        else:
            with _unknown("xiaox_connection_lost"):
                await asyncio.wait_for(pending, timeout=5)
            assert runtime._client is None
        assert not runtime._streaming and runtime.turn_id == ""
    assert _methods(log).count("turn/start") == 1


@pytest.mark.parametrize("settles", [True, False])
@pytest.mark.parametrize("failure", ["xiaox_connection_lost", "xiaox_timeout"])
async def test_notification_loss_while_original_turn_receipt_is_pending(
    config, fake_runtime, monkeypatch, settles, failure
):
    timeout = 0.3 if failure == "xiaox_timeout" else config.turn_timeout_seconds
    async with _started(config, fake_runtime, turn_timeout_seconds=timeout) as (runtime, log):
        mode = "late-terminal-receipt" if settles else "still-running-receipt"
        async with aclosing(runtime.stream_turn(mode)) as stream:
            assert (await anext(stream))["method"] == "turn/started"
            assert (await anext(stream))["method"] == "item/agentMessage/delta"
            if failure == "xiaox_connection_lost":
                monkeypatch.setattr(type(runtime._client), "next_notification", lambda *_: None)
            if settles:
                terminal, message = [event async for event in stream]
                assert (terminal["method"], message["method"]) == ("turn/completed", "item/completed")
                assert terminal["payload"]["turn"]["status"] == "completed"
                assert message["payload"]["item"]["text"] == "readback reply"
                assert terminal["observation_source"] == message["observation_source"] == "native_snapshot"
            else:
                with _unknown(failure):
                    await anext(stream)
                assert runtime._client is None
            assert not runtime._streaming and runtime.turn_id == ""
    calls = _messages(log)
    assert sum(row.get("method") == "turn/start" for row in calls) == 1
    reads = [row["params"] for row in calls if row.get("method") == "thread/read"]
    assert reads == [{"threadId": "thread-1", "includeTurns": True}] * (2 if settles else 3)


@pytest.mark.parametrize("operation", ["turn", "compact"])
@pytest.mark.parametrize(
    "method,mutation",
    [
        ("turn/started", {"turnId": "foreign-turn"}),
        ("turn/started", {"turnId": None}),
        ("item/completed", {"itemId": " "}),
        ("item/completed", {"item": {"id": 1}}),
        ("item/completed", {"item": {"id": "\x1f"}}),
        ("item/completed", {"turnId": "foreign-turn"}),
        ("item/completed", {"threadId": "foreign-thread"}),
        ("item/completed", {"threadId": None}),
        ("item/completed", {"itemId": "foreign-item"}),
        ("turn/completed", {"turnId": "foreign-turn"}),
    ],
)
async def test_native_notification_identity_fault_closes_original_operation(
    config, fake_runtime, monkeypatch, operation, method, mutation
):
    """Inject a misrouted envelope after decoding the original stdio frame."""
    emitted, injected = [], []
    async with _started(config, fake_runtime) as (runtime, log):
        process = runtime._client._proc

        def misroute(params):
            injected.append(method)
            return {**params, **mutation}

        _intercept(monkeypatch, runtime, method, misroute)
        with _unknown("xiaox_scope_mismatch", "xiaox_invalid_event"):
            if operation == "turn":
                async for event in runtime.stream_turn("normal"):
                    emitted.append(event)
            else:
                await runtime.compact_thread()
        assert runtime._client is None and process.poll() is not None
        assert not runtime._streaming
    assert injected == [method]
    assert not any("foreign-" in repr(event) for event in emitted)
    requests = _methods(log)
    assert requests.count("turn/start") == int(operation == "turn")
    assert requests.count("thread/compact/start") == int(operation == "compact")


@pytest.mark.parametrize("failure,code", [(OSError, "xiaox_compaction_failed"), (TimeoutError, "xiaox_timeout")])
async def test_native_compaction_failure_closes_uncommitted_session(config, monkeypatch, failure, code):
    from app.infrastructure.xiaox import sampling_io

    async def stream(*args):
        if failure is TimeoutError:
            raise TimeoutError
        yield "data"

    monkeypatch.setattr(sampling_io, "model_lines", stream)
    async with XiaoxTransport(replace(config, sampling_limits=(4096, 2))) as runtime:
        path = runtime.runtime_dir / "binding.json"
        path.write_text("original")
        runtime.thread_id = "xcagi-test"
        runtime._sampler = Mock()
        runtime._sampler.compact_result.return_value = "uncommitted"
        monkeypatch.setattr(runtime, "_checkpoint", Mock(side_effect=OSError))
        with _unknown(code):
            await runtime.compact_thread()
        assert path.read_text() == "original" and runtime._sampler is None
        assert not runtime._sampling_open and not runtime._streaming and not runtime.turn_id
        with pytest.raises(XiaoxTransportError, match="No idle scoped thread"):
            await runtime.compact_thread()


@pytest.mark.parametrize("omit_item", [False, True])
async def test_compaction_keeps_one_native_turn_and_requires_its_completed_item(
    config, fake_runtime, monkeypatch, omit_item
):
    async with _started(config, fake_runtime) as (runtime, log):
        if omit_item:
            _intercept(monkeypatch, runtime, "item/completed", None)
            with _unknown("xiaox_compaction_failed"):
                await runtime.compact_thread()
            assert runtime._client is None
        else:
            assert await runtime.compact_thread() == {
                "thread_id": "thread-1",
                "turn_id": "turn-1",
                "item_id": "compact-1",
            }
            assert runtime._client is not None
        assert not runtime._streaming
    requests = _methods(log)
    assert requests.count("thread/compact/start") == 1
    assert "turn/start" not in requests


@pytest.mark.parametrize("invalid_id", ["", " ", 1, None])
async def test_empty_started_turn_is_never_projected_or_replayed(
    config, fake_runtime, monkeypatch, invalid_id
):
    emitted = []
    async with _started(config, fake_runtime) as (runtime, log):
        def empty_turn(result):
            assert result["turn"]["id"] == "turn-1"
            return {**result, "turn": {**result["turn"], "id": invalid_id}}

        _intercept(monkeypatch, runtime, "turn/start", empty_turn)
        with _unknown("xiaox_invalid_event"):
            async for event in runtime.stream_turn("normal"):
                emitted.append(event)
        assert runtime._client is None and not runtime._streaming
    assert emitted == []
    assert _methods(log).count("turn/start") == 1


@pytest.mark.parametrize("cancellation", ["caller", "total_deadline"])
async def test_compaction_completion_cannot_swallow_cancellation(
    config, fake_runtime, monkeypatch, cancellation
):
    async with _started(config, fake_runtime, turn_timeout_seconds=2) as (runtime, log):
        client, process = runtime._client, runtime._client._proc
        original_to_thread, original_timeout = asyncio.to_thread, asyncio.timeout
        unregister = Mock(wraps=client.unsubscribe)

        async def deliver_at_cancellation(fn, *args, **kwargs):
            result = await original_to_thread(fn, *args, **kwargs)
            if fn.__name__ == "next_notification" and result["method"] == "turn/completed":
                # The terminal frame is ready. Deliver it and cancellation
                # in one loop iteration, before the awaiting task resumes.
                loop = asyncio.get_running_loop()
                handoff = loop.create_future()
                loop.call_soon(handoff.set_result, result)
                if cancellation == "caller":
                    loop.call_soon(compacting.cancel)
                else:
                    deadlines[0].reschedule(loop.time())
                return await handoff
            return result

        with monkeypatch.context() as timing:
            deadlines = _turn_deadlines(timing, runtime.config)
            timing.setattr(asyncio, "to_thread", deliver_at_cancellation)
            timing.setattr(client, "unsubscribe", unregister)
            compacting = asyncio.create_task(runtime.compact_thread())
            async with original_timeout(10):
                if cancellation == "caller":
                    with pytest.raises(asyncio.CancelledError):
                        await compacting
                    assert compacting.cancelled()
                else:
                    with pytest.raises(XiaoxTransportError) as caught:
                        await compacting
                    assert caught.value.code == "xiaox_timeout"
                    assert deadlines[0].expired()
        unregister.assert_called_once()
        assert runtime._client is None and runtime._streaming is False
        assert process.poll() is not None
    methods = _methods(log)
    assert methods.count("thread/compact/start") == 1
    assert "turn/start" not in methods


async def test_unpinned_runtime_is_rejected_before_creating_thread(config, fake_runtime):
    binary, log = fake_runtime
    binary.write_text(binary.read_text().replace("0.171.0", "0.172.0-alpha.2"))
    with pytest.raises(XiaoxTransportError) as caught:
        async with XiaoxTransport(replace(config, codex_bin=str(binary))):
            pytest.fail("wrong runtime entered")
    assert caught.value.code == "xiaox_runtime_version_mismatch"
    assert "thread/start" not in _methods(log)


async def test_inherited_instruction_sources_are_rejected(config, fake_runtime):
    binary, log = fake_runtime
    binary.write_text(
        binary.read_text().replace(
            '"instructionSources":[]', '"instructionSources":["/host/AGENTS.md"]'
        )
    )
    async with XiaoxTransport(replace(config, codex_bin=str(binary))) as runtime:
        with pytest.raises(XiaoxTransportError) as caught:
            await runtime.start_thread()
        assert caught.value.code == "xiaox_policy_mismatch"
    assert "turn/start" not in _methods(log)


@pytest.mark.parametrize("pipe_available", [True, False])
def test_windowed_launcher_uses_only_stdio_win32_pipes_and_owned_job(
    monkeypatch, tmp_path, pipe_available
):
    from app.infrastructure.xiaox import launcher

    events, spawned = [], []
    plan = {
        "state_dir": str(tmp_path),
        "workspace": str(tmp_path),
        "job_name": "owned-job",
        "binary": "C:\\managed\\xiaox.exe",
        "provider_token": "scope",
        "mcp_token": "scope",
    }
    kernel = SimpleNamespace(
        OpenJobObjectW=lambda *_: events.append("open") or 99,
        AssignProcessToJobObject=lambda *_: events.append("assign") or True,
        GetCurrentProcess=lambda: -1,
        CloseHandle=lambda *_: events.append("close") or True,
        SetDllDirectoryW=lambda *_: events.append("dll") or True,
        GetStdHandle=lambda number: {-10: 100, -11: 101, -12: 102}[number],
        GetFileType=lambda handle: 3 if pipe_available or handle != 100 else 0,
    )

    def create_process(arguments, **kwargs):
        events.append("spawn")
        spawned.append((arguments, kwargs))
        return SimpleNamespace(pid=4242, wait=lambda: 0)

    monkeypatch.setattr(launcher, "_windows_kernel", lambda: kernel)
    monkeypatch.setattr(subprocess, "Popen", create_process)
    monkeypatch.setattr(
        subprocess, "STARTUPINFO", lambda: SimpleNamespace(dwFlags=0), raising=False
    )
    monkeypatch.setattr(subprocess, "STARTF_USESTDHANDLES", 0x100, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(os, "get_handle_inheritable", lambda _: False, raising=False)
    monkeypatch.setattr(os, "set_handle_inheritable", lambda *_: None, raising=False)
    with monkeypatch.context() as windowed:
        windowed.setattr(sys, "platform", "win32")
        windowed.setattr(sys, "frozen", True, raising=False)
        for stream in ("stdin", "stdout", "stderr"):
            windowed.setattr(sys, stream, None)
        with pytest.raises(SystemExit) as stopped:
            launcher._run_windows(plan, plan["binary"], {"PATH": "managed"})
    assert stopped.value.code == (0 if pipe_available else 1)
    if not pipe_available:
        assert not spawned
        assert json.loads((tmp_path / "launcher-status.json").read_text())["phase"] == "failed"
        return
    assert events == ["open", "assign", "close", "dll", "spawn"]
    arguments, options = spawned[0]
    assert arguments == [plan["binary"], "app-server", "--listen", "stdio://"]
    assert options["env"] == {"PATH": "managed"}
    assert options["cwd"] == plan["workspace"]
    assert options["close_fds"] is True
    assert options["creationflags"] == 0x08000000
    startup = options["startupinfo"]
    assert startup.dwFlags & 0x100
    assert [startup.hStdInput, startup.hStdOutput, startup.hStdError] == [100, 101, 102]
    assert startup.lpAttributeList == {"handle_list": [100, 101, 102]}
    diagnostic = json.loads((tmp_path / "launcher-status.json").read_text())
    assert diagnostic["stdio_pipes"] == [True, True, True]
    assert diagnostic["cli_pid"] == 4242
    assert not {"provider_token", "mcp_token", "job_name", "env"} & diagnostic.keys()


@pytest.mark.parametrize(
    "mode,first_item", [("late-message", "item/started"), ("delta-only", "item/agentMessage/delta")]
)
async def test_native_terminal_readback_recovers_missing_message(config, fake_runtime, mode, first_item):
    async with _started(config, fake_runtime) as (runtime, log):
        events = [event async for event in runtime.stream_turn(mode)]
        assert [row["method"] for row in events] == [
            "turn/started", first_item, "turn/completed", "item/completed",
        ]
        assert events[2]["terminal_readback_pending"] is True
        assert events[3]["observation_source"] == "native_snapshot"
        assert events[3]["payload"]["item"]["text"] == "readback reply"
    methods = _methods(log)
    assert methods.count("turn/start") == methods.count("thread/read") == 1


def test_readback_recovers_original_items_in_snapshot_order_without_inventing_status(config):
    runtime = XiaoxTransport(config)
    runtime.thread_id, runtime.turn_id = "thread-1", "turn-1"
    kinds = {
        "z-tool": "mcpToolCall",
        "a-message": "agentMessage",
        "running": "mcpToolCall",
        "missing-status": "mcpToolCall",
        "wrong-kind": "agentMessage",
        "duplicate": "agentMessage",
        "null": "agentMessage",
        "missing-text": "agentMessage",
        "absent": "agentMessage",
    }
    observations = TurnItems()
    for key, kind in kinds.items():
        observations.start(key, kind)
    observations.start("wrong-kind", "reasoning")  # A repeat cannot change its original type.
    turn = {
        "id": "turn-1",
        "status": "completed",
        "itemsView": "full",
        "items": [
            {"id": "z-tool", "type": "mcpToolCall", "status": "failed"},
            {"id": "a-message", "type": "agentMessage", "text": "original answer"},
            {"id": "running", "type": "mcpToolCall", "status": "inProgress"},
            {"id": "missing-status", "type": "mcpToolCall"},
            {"id": "wrong-kind", "type": "reasoning"},
            {"id": "duplicate", "type": "agentMessage", "text": "one"},
            {"id": "duplicate", "type": "agentMessage", "text": "two"},
            {"id": "null", "type": "agentMessage", "text": "draft", "status": None},
            {"id": "missing-text", "type": "agentMessage"},
            {"id": "unobserved", "type": "agentMessage", "text": "not observed"},
        ],
    }
    for mutation in ({"id": "foreign"}, {"itemsView": "summary"}, {"status": "inProgress"}):
        assert list(runtime._readback_items({**turn, **mutation}, observations)) == []
    paused = runtime._readback_items(turn, observations)
    assert next(paused)["item_id"] == "z-tool"
    paused.close()
    assert observations.pending_kind("a-message") == "agentMessage"
    recovered = list(runtime._readback_items(turn, observations))
    assert [row["item_id"] for row in recovered] == ["z-tool", "a-message"]
    assert recovered[0]["payload"]["item"]["status"] == "failed"
    assert all(row["observation_source"] == "native_snapshot" for row in recovered)
    observations.start("a-message", "agentMessage")  # A late delta cannot reopen a completed item.
    pending = {key for key in kinds if observations.pending_kind(key)}
    assert pending == kinds.keys() - {"a-message", "z-tool"}
    assert list(runtime._readback_items(turn, observations)) == []


@pytest.mark.parametrize("cancellation", ["deadline", "caller", "unavailable"])
async def test_native_terminal_survives_optional_readback_deadline(
    config, fake_runtime, monkeypatch, cancellation
):
    async with _started(config, fake_runtime, turn_timeout_seconds=10) as (runtime, log):
        deadlines = _turn_deadlines(monkeypatch, runtime.config)
        reads = []

        async def interrupted_readback(turn_id):
            reads.append(turn_id)
            if cancellation == "unavailable":
                return None
            if cancellation == "deadline":
                deadlines[0].reschedule(asyncio.get_running_loop().time())
            else:
                asyncio.current_task().cancel()
            await asyncio.sleep(0)
            pytest.fail("readback was not interrupted")

        monkeypatch.setattr(runtime, "_read_terminal_turn", interrupted_readback)
        async with aclosing(runtime.stream_turn("late-message")) as stream:
            assert (await anext(stream))["method"] == "turn/started"
            assert (await anext(stream))["method"] == "item/started"
            terminal = await anext(stream)
            assert terminal["method"] == "turn/completed"
            assert terminal["payload"]["turn"]["status"] == "completed"
            assert terminal["terminal_readback_pending"] is True
            assert not reads
            with pytest.raises(asyncio.CancelledError if cancellation == "caller" else StopAsyncIteration):
                await anext(stream)
            assert reads == ["turn-1"]
            assert deadlines[0].expired() == (cancellation == "deadline")
            assert runtime._streaming is False
            assert runtime.turn_id == ""
    assert _methods(log).count("turn/start") == 1


def test_native_workspace_pins_permissions_and_rejects_expanded_sandbox(config):
    import tomllib

    from xcagi_core import thread_binding, wire_thread, wire_thread_id

    runtime = XiaoxTransport(replace(config, native_workspace=True))
    runtime._prepare()
    settings = tomllib.loads((runtime.runtime_dir / "config.toml").read_text())
    assert settings["features"]["shell_tool"] and settings["features"]["unified_exec"]
    assert settings["shell_environment_policy"]["inherit"] == "core"
    profile = settings["default_permissions"]
    filesystem = {":minimal": "read", ":workspace_roots": "write"}
    if sys.platform == "darwin":
        filesystem.update({"/private/tmp": "none", "/private/var/tmp": "none"})
    assert settings["permissions"][profile] == {
        "filesystem": filesystem, "network": {"enabled": False}
    }
    assert thread_binding("a", "t", "m", True) != thread_binding("a", "t", "m", False)
    for resume in (None, "t"):
        _, params = wire_thread("/task", "m", "", resume, True)
        assert params["permissions"] == profile and "sandbox" not in params
    sandbox = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False,
                   "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
    reply = dict(params, thread={"id": "t"}, sandbox=sandbox, activePermissionProfile={"id": profile})
    assert wire_thread_id("/task", "m", reply, True) == "t"
    assert wire_thread_id("/task", "m", reply, False) is None
    assert wire_thread_id("/task", "m", dict(reply, activePermissionProfile=None), True) is None
    for patch in ({"networkAccess": True}, {"writableRoots": ["/"]}, {"excludeSlashTmp": False}):
        assert wire_thread_id("/task", "m", dict(reply, sandbox={**sandbox, **patch}), True) is None


@pytest.mark.parametrize("cancel", [True, False])
async def test_snapshot_can_expire_without_stealing_the_next_reply(config, fake_runtime, cancel):
    async with _started(config, fake_runtime) as (runtime, log):
        owner = runtime._client
        async with aclosing(runtime.stream_turn("delayed-snapshot")) as stream:
            assert (await anext(stream))["method"] == "turn/started"
            assert (await anext(stream))["method"] == "item/started"
            assert (await anext(stream))["terminal_readback_pending"]
            if not cancel:
                runtime.config = replace(runtime.config, timeout_seconds=0.25)
            pending = asyncio.create_task(anext(stream))
            async with asyncio.timeout(2):
                while '"thread/read"' not in log.read_text():
                    await asyncio.sleep(0.01)
                if cancel:
                    pending.cancel()
                with pytest.raises(asyncio.CancelledError if cancel else StopAsyncIteration):
                    await pending
        assert runtime._client is owner and not runtime._streaming
        runtime.config = config
        # The peer sends the old snapshot immediately before this acknowledgement.
        assert (await runtime.compact_thread())["item_id"] == "compact-1"
        assert _methods(log).count("thread/read") == _methods(log).count("turn/start") == 1


async def test_linux_workspace_reexec_reads_only_the_resolved_binary(config, fake_runtime, monkeypatch):
    import tomllib

    from app.infrastructure.xiaox import transport

    monkeypatch.setattr(transport, "sys", SimpleNamespace(platform="linux"))
    binary, _ = fake_runtime
    real = binary.rename(binary.with_name('pinned "runtime"')).resolve()
    binary.symlink_to(real)
    options = replace(config, codex_bin=str(binary), native_workspace=True)
    async with XiaoxTransport(options) as runtime:
        policy = tomllib.loads((runtime.runtime_dir / "config.toml").read_text())
        assert policy["permissions"][policy["default_permissions"]] == {
            "filesystem": {":minimal": "read", ":workspace_roots": "write", str(real): "read"},
            "network": {"enabled": False},
        }
    wildcard = real.rename(real.with_name("runtime*"))
    with pytest.raises(ValueError, match="exact runtime executable"):
        runtime._prepare(wildcard)
    with pytest.raises(ValueError, match="exact runtime executable"):
        runtime._prepare(wildcard.parent)


def test_native_sampling_sends_checked_text_and_structured_events():
    options = {"tools": [{"name": "task_evidence", "inputSchema": {"type": "object"}}], "items": []}
    sampler = Sampling("scope", "thread", "model", "", json.dumps(options), None)
    sampler.start("turn", 65536, 1, "查询库存", None, None)
    fits = Mock(return_value=True)
    kind, body = sampler.poll_host(fits_context=fits)
    assert kind == "sample" and body is fits.call_args.args[0]
    sampler.push_host('data: {"type":"response.created","response":{"model":"model"}}')
    sampler.push_host("")
    event = {"type": "response.output_text.delta", "item_id": "msg", "delta": "已"}
    notices = sampler.push_host("data: " + json.dumps(event)) + sampler.push_host("")
    assert notices[0]["params"]["delta"] == "已"


@pytest.mark.parametrize("stop", ["abandon", "deadline", "idle", "interrupt", "persist"])
async def test_native_stream_only_commits_a_delivered_turn(config, monkeypatch, stop):
    from app.infrastructure.xiaox import sampling_io

    monkeypatch.setitem(sys.modules, "codex_cli_bin", None)

    async def catalog(_):
        return [{"name": "task_evidence", "inputSchema": {"type": "object"}}]

    attempted = []
    async def response(_, body):
        attempted.append(body)
        if stop == "deadline":
            await asyncio.sleep(0.25)
        if stop == "interrupt":
            await runtime.interrupt()
        message = {"type": "message", "role": "assistant", "id": "reply",
                   "content": [{"type": "output_text", "text": "ready"}]}
        yield "data: " + json.dumps({"type": "response.completed", "response": {
            "model": config.model, "status": "completed", "output": [message],
            "usage": {"input_tokens": 3, "output_tokens": 1}}})
        yield ""

    monkeypatch.setattr(sampling_io, "list_tools", catalog)
    monkeypatch.setattr(sampling_io, "model_lines", response)
    options = replace(config, sampling_limits=(65536, 2), turn_timeout_seconds=0.05 if stop in ("deadline", "idle") else 5)
    async with XiaoxTransport(options) as runtime:
        thread = await runtime.start_thread()
        path = runtime.runtime_dir / "binding.json"
        saved = path.read_bytes()
        if stop == "persist":
            monkeypatch.setattr(runtime, "_checkpoint", Mock(side_effect=OSError))
        async with aclosing(runtime.stream_turn("one")) as stream:
            assert (await anext(stream))["method"] == "turn/started"
            if stop != "abandon":
                if stop == "idle":
                    await asyncio.sleep(0.08)
                code = {"idle": "xiaox_timeout", "deadline": "xiaox_timeout", "interrupt": "xiaox_interrupted",
                        "persist": "xiaox_request_failed"}[stop]
                with _unknown(code):
                    async for event in stream:
                        assert event["method"] != "turn/completed"
        assert len(attempted) == int(stop not in ("abandon", "idle"))
        assert runtime._sampler is None and not runtime._sampling_open and not runtime.turn_id
        assert path.read_bytes() == saved
        assert not (runtime.runtime_dir / "config.toml").exists()
    async with XiaoxTransport(options) as resumed:
        assert await resumed.resume_thread(thread) == thread


async def test_native_model_read_timeout_uses_turn_deadline(config, monkeypatch):
    import httpx

    from app.infrastructure.xiaox import sampling_io

    captured = []
    original = httpx.AsyncClient

    def client(*args, **kwargs):
        captured.append(kwargs["timeout"])
        kwargs["transport"] = httpx.MockTransport(
            lambda req: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content="data: test\n\n"
            )
        )
        return original(*args, **kwargs)

    monkeypatch.setattr(sampling_io.httpx, "AsyncClient", client)
    assert [line async for line in sampling_io.model_lines(config, "{}")] == ["data: test", ""]
    assert captured[0].connect == config.timeout_seconds
    assert captured[0].read == config.turn_timeout_seconds


async def test_native_mcp_read_timeout_uses_turn_deadline(config, monkeypatch):
    import httpx2
    import mcp
    from mcp.client import streamable_http

    from app.infrastructure.xiaox import sampling_io

    captured = []
    session = SimpleNamespace(initialize=AsyncMock(), call_tool=AsyncMock())
    session.call_tool.return_value.model_dump_json = lambda **kwargs: "{}"

    @asynccontextmanager
    async def client(**kwargs):
        captured.append(kwargs["timeout"])
        yield object()

    @asynccontextmanager
    async def stream(*args, **kwargs):
        yield ()

    @asynccontextmanager
    async def new_session(*args, **kwargs):
        captured.append(kwargs["read_timeout_seconds"])
        yield session

    monkeypatch.setattr(httpx2, "AsyncClient", client)
    monkeypatch.setattr(streamable_http, "streamable_http_client", stream)
    monkeypatch.setattr(mcp, "ClientSession", new_session)
    sampler = Mock()
    name = next(iter(config.mcp_tools))
    await sampling_io.call_tools(config, [{"name": name, "arguments": {}, "meta": {"callId": "c"}}], sampler)
    assert captured[0].connect == config.timeout_seconds
    assert captured[0].read == captured[1] == config.turn_timeout_seconds
    sampler.settle.assert_called_once()
    async with sampling_io._session(config):
        pass
    assert captured[2].connect == captured[2].read == captured[3] == config.timeout_seconds


def test_native_ledger_terminal_states_are_not_provider_states():
    from xcagi_core import MODEL_TERMINAL_STATES, RESPONSES_TERMINAL_STATES

    assert {"completed", "failed", "cancelled"} == MODEL_TERMINAL_STATES
    assert {"completed", "failed", "incomplete"} == RESPONSES_TERMINAL_STATES


@pytest.mark.parametrize("prior_turn", [True, False])
async def test_native_context_budget_compacts_only_complete_prior_turns(config, monkeypatch, prior_turn):
    import pickle

    from app.infrastructure.xiaox import sampling_io
    from app.infrastructure.xiaox.model_gateway import native_context_budget
    from app.infrastructure.xiaox.policy import ModelRoute

    route = ModelRoute(
        base_url="http://127.0.0.1:19101/v1", model=config.model,
        provider_id="local", upstream_vendor="local", context_window=4096,
        max_output_tokens=256, credential="private-route-secret",
    )
    check = native_context_budget(route)
    packed = pickle.dumps(check)
    assert b"private-route-secret" not in packed
    check = pickle.loads(packed)
    attempted = []

    async def catalog(_):
        return [{"name": "task_evidence", "inputSchema": {"type": "object"}}]

    async def response(_, raw):
        assert check(raw)
        attempted.append(json.loads(raw))
        message = {"type": "message", "role": "assistant", "id": "reply",
                   "content": [{"type": "output_text", "text": "ready"}]}
        yield "data: " + json.dumps({"type": "response.completed", "response": {
            "model": config.model, "status": "completed", "output": [message],
            "usage": {"input_tokens": 3, "output_tokens": 1}}})
        yield ""

    monkeypatch.setattr(sampling_io, "list_tools", catalog)
    monkeypatch.setattr(sampling_io, "model_lines", response)
    options = replace(config, context_window=4096, auto_compact_token_limit=3840, sampling_limits=(65536, 1),
                      request_fits_context=check, turn_timeout_seconds=5)
    long_text = "业务原文。" * 2000
    history = [{"role": "user", "content": long_text},
               {"role": "assistant", "content": "settled"}] if prior_turn else None
    async with XiaoxTransport(options) as runtime:
        await runtime.start_thread(history=history)
        path = runtime.runtime_dir / "binding.json"
        before = path.read_bytes()
        if prior_turn:
            events = await _collect_turn(runtime, "new task")
            assert events[-1]["method"] == "turn/completed"
            assert len(attempted) == 1
            assert len(attempted[0]["input"]) == 1
            assert attempted[0]["input"][0]["content"][0]["text"] == "new task"
            saved = json.loads(path.read_bytes())
            assert saved["start"] == 2
            assert saved["items"][0]["content"][0]["text"] == long_text
        else:
            with _unknown("xiaox_context_limit"):
                await _collect_turn(runtime, long_text)
            assert not attempted
            assert path.read_bytes() == before


async def test_native_thread_creation_never_replaces_a_concurrent_binding(config, monkeypatch):
    from app.infrastructure.xiaox import sampling_io

    options = replace(config, sampling_limits=(65536, 2))
    async with XiaoxTransport(options) as first, XiaoxTransport(options) as second:
        async def catalog(_):
            return [{"name": "task_evidence", "inputSchema": {"type": "object"}}]

        async def interleave(_):
            monkeypatch.setattr(sampling_io, "list_tools", catalog)
            await first.start_thread()
            return await catalog(_)

        monkeypatch.setattr(sampling_io, "list_tools", interleave)
        with pytest.raises(XiaoxTransportError) as conflict:
            await second.start_thread()
        assert conflict.value.code == "xiaox_scope_mismatch"
        assert not second.thread_id
    async with XiaoxTransport(options) as restored:
        assert await restored.resume_thread(first.thread_id) == first.thread_id
