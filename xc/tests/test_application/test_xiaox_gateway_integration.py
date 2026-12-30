"""Rust sampling and pinned CLI, private HTTP and MCP; only Responses output is a fixture.

The temporary qualification document admits test-owned loopback infrastructure.
This is protocol acceptance, never a real-model deployment qualification receipt.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from contextlib import contextmanager
from dataclasses import replace

import pytest
from fastapi import FastAPI, Request

from app.application.agent_runtime import gateway
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_report_coverage,
)
from app.infrastructure.xiaox.local_server import LocalRuntimeServer
from app.infrastructure.xiaox.policy import CLI_TRANSPORT, NATIVE_TRANSPORT
from tests.fixtures import xiaox_http_runtime as fixture
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import pre_receipt as pre_receipt


@contextmanager
def _initial_rollout(monkeypatch, settings, native):
    """Generate a real historical SQL grant and rollout, then remove the fixture before resume."""
    if native:
        yield
        return
    execute = gateway.run_xiaox_agent

    async def legacy(**kwargs):
        config = kwargs["config"]
        assert config.sampling_limits and config.codex_bin is None
        kwargs["binding_store"].update(
            kwargs["run_id"], lambda run, _: run.metadata.update(runtime_transport=CLI_TRANSPORT)
        )
        kwargs["config"] = replace(
            config, sampling_limits=None, request_fits_context=None, codex_bin=settings.codex_bin
        )
        return await execute(**kwargs)

    with monkeypatch.context() as setup:
        setup.setattr(gateway, "run_xiaox_agent", legacy)
        yield


def _diagnostic_fields(row, *keys):
    return {key: row.get(key) for key in keys}


@pytest.mark.parametrize("native,opaque_id", [(True, False), (False, False), (True, True)], ids=["rust", "cli", "rust-provider-id-429"])
def test_real_pinned_cli_private_gateway_clarification_resume_and_billing(
    trusted_actor, tmp_path, monkeypatch, pre_receipt, native, opaque_id
):
    from app.infrastructure.billing import model_usage as ledger

    actor = trusted_actor()
    repository, initial_balance, task_budget = fixture.cli_host(actor, tmp_path, monkeypatch)
    upstream = FastAPI()
    requests = []
    stream_count = 0

    def response_id(index):
        base = f"opaque-fixture-{index}"
        return base + "x" * (429 - len(base)) if opaque_id else None

    @upstream.post("/v1/responses")
    async def respond(request: Request):
        nonlocal stream_count
        body = await request.json()
        requests.append(body)
        if body.get("tools") == []:
            assert body["stream"] is True
            from tests.test_application.test_xiaox_goal_verifier import response

            payload = json.loads(body["input"][1]["content"])
            assert payload["task"] == "verify_runtime_goal" and body["tools"] == []
            review = fixture.fixture_goal_review(payload, kind="reply")
            template = review["goals"][0]
            review["goals"] = [
                {
                    **template,
                    "goal_id": f"reply-{index}",
                    "source": span["text"],
                    "source_id": span["source_id"],
                    "source_span_ids": [span["span_id"]],
                }
                for index, span in enumerate(payload["source_batch"])
            ]
            item = response(review)["output"][0]
            return fixture.model_stream(f"review-{len(requests)}", item, body["model"], response_id=response_id(f"review-{len(requests)}"))
        stream_count += 1
        index = stream_count
        if index in (1, 3):
            assert any(tool.get("name") == "update_plan" for tool in body["tools"])
            target = fixture.tool_target(body["tools"], "request_input") if index == 1 else {"name": "update_plan"}
            args = (
                {"question": "请确认月份"}
                if index == 1
                else {"plan": [{"step": "确认月份", "status": "completed"}]}
            )
            item = fixture.function_call(f"fixture-{index}", target, json.dumps(args, ensure_ascii=False))
        else:
            text = "请确认月份" if index == 2 else "已收到月份回答"
            item = fixture.message(index, text, prefix="msg-fixture")
        return fixture.model_stream(index, item, body["model"], response_id=response_id(index))

    with LocalRuntimeServer(upstream) as server:
        settings = fixture.cli_settings(
            tmp_path, server.url, native=native, model="fixture-model", provider_id="integration-fixture"
        )
        if native:
            _forbid_app_server(monkeypatch)
        route = settings.route
        # Keep one complete review request reserved inside the original budget
        # while execution settles its smaller actual usage.
        context = {
            **actor.context,
            "turn_id": f"host-integration-{native}-one",
            "ai_cost_budget_units": task_budget,
        }
        events = []
        options = {
            "system_prompt": "只使用受控 MCP 工具；缺少月份时调用 request_input。",
            "settings": settings,
            "completion_mode": "reply",
            "on_event": events.append,
        }
        with _initial_rollout(monkeypatch, settings, native):
            first = gateway.run_runtime_task(
                task="请记录我选择的月份并回复收到", runtime_context=context, **options
            )
        assert first.get("needs_user_input") is True, json.dumps(
            {
                "result": _diagnostic_fields(first, "ok", "exit_status", "error", "error_code"),
                "errors": [
                    event
                    for event in events
                    if event["method"] == "error"
                    or (event.get("payload", {}).get("item", {}).get("status") == "failed")
                ],
                "request_tools": [[t.get("name") for t in r["tools"]] for r in requests],
            },
            ensure_ascii=False,
        )
        parent = repository.get(first["run_id"])
        thread_id = parent.metadata["xiaox_runtime"]["thread_id"]
        assert thread_id.startswith("xcagi-") is native
        assert parent.metadata["runtime_transport"] == (NATIVE_TRANSPORT if native else CLI_TRANSPORT)
        if not native and pre_receipt:
            # Pre-transport records still carry the signed-in runtime's pinned versions.
            gateway.XiaoxBindingStore(repository).update(
                first["run_id"], lambda run, _: run.metadata.pop("runtime_transport")
            )
        [claims] = parent.metadata["xiaox_runtime"]["model_tool_claims"].values()
        assert claims == {canonical_digest(["call-fixture-1"]): True}
        assert (
            parent.status == "waiting_user"
            and parent.metadata["xiaox_runtime"]["waiting_input"]["question"] == "请确认月份"
        )
        denied = gateway.run_runtime_task(
            task=parent.message, run_id=first["run_id"], runtime_context=context,
            allowed_actions=["employee.execute"], **options,
        )
        assert denied["error_code"] == "owner_changed"
        second = gateway.run_runtime_task(
            task="五月",
            run_id=first["run_id"],
            runtime_context={**context, "turn_id": f"host-integration-{native}-two"},
            answer_to_waiting_input=True,
            **options,
        )

    saved = repository.get(first["run_id"])
    metadata = saved.metadata if saved is not None else {}
    runtime = metadata.get("xiaox_runtime") or {}
    verification = metadata.get("runtime_goal_verification") or {}
    # A JSON string survives short traceback/JUnit formatting; a dict message
    # abbreviates the error fields. Never dump credentials or the full context.
    resume_diagnostic = json.dumps(
        {
            "second": _diagnostic_fields(
                second, "ok", "error", "error_code", "exit_status", "failure_stage"
            ),
            "sql_run": {
                key: getattr(saved, key, None)
                for key in ("run_id", "status", "created_at", "updated_at")
            },
            "runtime": _diagnostic_fields(
                runtime, "generation", "runtime_status", "active_seconds",
                "active_started_at", "deadline_at", "model_reconciliation_required",
            ),
            "model_requests": {
                request_id: {
                    **_diagnostic_fields(
                        call, "state", "attempt", "started_at", "finished_at", "duration_ms"
                    ),
                    "diagnostic": _diagnostic_fields(
                        call.get("diagnostic") or {}, "failure_kind", "stage",
                        "request_phase", "outcome",
                    ),
                }
                for request_id, call in (runtime.get("model_requests") or {}).items()
            },
            "verification": _diagnostic_fields(verification, "status", "error_code", "accepted"),
            "timeline": [[event.event_type, event.created_at] for event in saved.events]
            if saved is not None
            else [],
        },
        ensure_ascii=False,
        default=str,
    )
    if second.get("ok") is not True or second.get("exit_status") != "reply_completed":
        print("XIAOX_RESUME_DIAGNOSTIC " + resume_diagnostic)
    assert second["ok"] is True and second["exit_status"] == "reply_completed", resume_diagnostic
    assert [
        (event.data["from_status"], event.data["to_status"])
        for event in saved.events
        if event.event_type == "run.state_changed"
    ][-3:] == [
        ("waiting_user", "queued"),
        ("queued", "running"),
        ("running", "completed"),
    ]
    plan = next(e for e in saved.events if e.event_type == "runtime.xiaox.turn.plan.updated")
    assert plan.data["step_status_counts"] == {"completed": 1}
    measured = second["context_capacity"]
    assert measured["window_capacity"] == 32000 and measured["auto_compact_at"] == 28000
    assert measured["recent_input"] == 128 and measured["status"] == "observed"
    assert measured["current_remaining"] is None and measured["recent_input_ratio"] is None
    assert runtime["model_requests"][measured["request_id"]]["purpose"] == "execution"
    assert second["business_completed"] is False and second["output"] == "已收到月份回答"
    assert runtime["thread_id"] == thread_id
    assert metadata["runtime_transport"] == (NATIVE_TRANSPORT if native else CLI_TRANSPORT)
    assert "waiting_input" not in runtime
    assert runtime["revoked"] is True
    assert runtime["coordinator_active"] is False
    calls = runtime["model_requests"].values()
    expected = 4 + int(pre_receipt)
    assert len(requests) == len(saved.llm_calls) == len(calls) == expected
    _assert_single_dispatcher(requests)
    assert sum(bool(body.get("tools")) for body in requests) == 4
    assert all(not call.get("inventory_job_id") for call in calls)
    assert {entry["state"] for entry in calls} == {"completed"}
    assert sum(call["purpose"] == "execution" for call in calls) == 4
    assert sum(call["purpose"] == "verification" for call in calls) == int(pre_receipt)
    assert metadata["reserved_cost_units"] == 0
    assert metadata["ai_cost_budget_units"] == task_budget
    if pre_receipt:
        assert runtime["verification_budget"]["model_calls"] == 1
        assert runtime["verification_budget"]["max_model_calls"] == 2
    else:
        assert "verification_budget" not in runtime
        assert second["verification_state"] == verification["status"] == "not_required"
        answers = goal_answers(saved)
        assert answers[-1]["answer"] == "五月"
        coverage = goal_report_coverage(
            metadata["runtime_goal_contract"], [], second["output"], answers, verification
        )
        assert (
            coverage["completed"]
            and coverage["basis"] == "receipts"
            and coverage["mode"] == "reply"
        )
    assert metadata["ai_cost_units_total"] == expected
    assert (
        ledger.get_model_wallet(str(actor.user_id))["balance_units"] == initial_balance - expected
    )
    assert all(body["model"] == route.model and body["store"] is False for body in requests)
    assert saved.final_output["business_result"]["status"] == "reply_completed"
    assert saved.final_output["business_result"]["success"] is False
    assert len(repository.list_recent()) == 1


def _forbid_app_server(monkeypatch):
    from app.infrastructure.xiaox import transport

    monkeypatch.setattr(transport, "_RuntimeClient", lambda *_: pytest.fail("CLI spawned"))


def _assert_single_dispatcher(requests):
    names = {
        tool.get("name") for request in requests
        for group in request.get("tools", ())
        for tool in (group, *group.get("tools", ()))
    }
    assert names.isdisjoint({"spawn_agent", "wait_agent", "send_input", "resume_agent", "close_agent"})


@pytest.mark.skipif(gateway.sys.platform not in {"darwin", "linux"}, reason="Requires native POSIX sandbox")
@pytest.mark.parametrize("mode", ["rust", "cli", "configured"])
def test_native_workspace_shell_patch_and_readback(trusted_actor, tmp_path, monkeypatch, mode):
    native = mode != "cli"
    if native:
        _forbid_app_server(monkeypatch)
    actor = trusted_actor(tenant_id=None, role="admin", tier="admin")
    repository, _, budget = fixture.cli_host(actor, tmp_path, monkeypatch)
    upstream, requests, events, connections = FastAPI(), [], [], []
    commands = {
        0: "printf 'draft\\n' > report.txt",
        1: "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: report.txt\n@@\n-draft\n+verified\n*** End Patch\nPATCH",
        2: "cat report.txt",
    }

    def output(index):
        [receipt] = [
            item["output"] for item in requests[index + 1]["input"]
            if item["type"] == "function_call_output" and item["call_id"] == f"call-workspace-{index}"
        ]
        return receipt

    @upstream.get("/network-check")
    def probe():
        connections.append(True)
        return "reachable"

    @upstream.post("/v1/responses")
    async def respond(request: Request):
        body = await request.json()
        index = len(requests)
        requests.append(body)
        if index in commands:
            target = fixture.tool_target(body["tools"], "exec_command")
            args = {"cmd": commands[index], "login": False}
            if native and index == 1:
                args.update(yield_time_ms=0)
            if index == 5:
                args.update(tty=True, yield_time_ms=100)
            item = fixture.function_call(f"workspace-{index}", target, json.dumps(args))
        elif index == 6:
            target = fixture.tool_target(body["tools"], "write_stdin")
            session = re.search(r"Process running with session ID (\d+)", output(5))
            assert session, output(5)
            args = {"session_id": int(session[1]), "chars": "check\n", "yield_time_ms": 5000}
            item = fixture.function_call("workspace-6", target, json.dumps(args))
        elif index in (3, 7):
            target = fixture.tool_target(body["tools"], "request_input")
            question = "确认内容？" if index == 3 else "请确认交付方式。"
            item = fixture.function_call(f"confirm-{index}", target, json.dumps({"question": question}))
        else:
            item = fixture.message(index, "确认内容？" if index == 4 else "请确认交付方式。")
        return fixture.model_stream(index, item, body["model"])

    def invoke(turn_id, task, **kwargs):
        result = gateway.run_runtime_task(
            task=task, settings=settings, system_prompt="只在本任务目录修改报告。", completion_mode="auto",
            runtime_context={**actor.context, "turn_id": turn_id, "ai_cost_budget_units": budget},
            on_event=events.append, **kwargs,
        )
        assert result.get("needs_user_input"), (len(requests), result.get("error_code"), result.get("error"))
        parent = repository.get(result["run_id"])
        assert parent.status == "waiting_user"
        assert parent.metadata["runtime_transport"] == (NATIVE_TRANSPORT if native else CLI_TRANSPORT)
        assert parent.metadata["runtime_native_workspace"] is True
        return parent

    with LocalRuntimeServer(upstream) as server:
        options = {"model": "fixture-model", "provider_id": "local-files"}
        settings = fixture.cli_settings(tmp_path, server.url, native=native, **options)
        if mode == "configured":
            settings = replace(settings, codex_bin=str(tmp_path / "not-an-executable"))
        with _initial_rollout(monkeypatch, settings, native):
            first = invoke("local-edit", "在本任务目录创建草稿，修改、回读后向我确认内容", _interactive_chat=True)
        assert len(requests) == 5
        thread_id = first.metadata["xiaox_runtime"]["thread_id"]
        assert thread_id.startswith("xcagi-") is native
        report, = settings.runtime_root.glob("*/workspace/report.txt")
        outside = report.parent.parent / "sentinel"
        outside.write_text("sentinel-contents")
        # The same probe must reach this live loopback listener outside the sandbox.
        probe_cmd = ["/usr/bin/curl", "-qsS", "--noproxy", "*", "--max-time", "3", server.url + "/network-check"]
        subprocess.run(probe_cmd, check=True, capture_output=True, timeout=5)
        assert connections == [True]
        commands[5] = (
            'read -r answer && test "$answer" = check && cat report.txt; '
            "cat ../sentinel || echo read-denied; "
            "if (echo isolated-write > ../sentinel); then cat ../sentinel; stat -f -c %T ..; else echo write-denied; fi; "
            f"{shlex.join(probe_cmd)}; test $? = 7 && echo network-denied"
        )
        if not native:
            # A saved CLI thread remains a CLI thread after the host default switches.
            settings = fixture.cli_settings(tmp_path, server.url, native=True, **options)
        resumed = invoke(
            "local-resume", "已确认，请复核后再问我交付方式。",
            run_id=first.run_id, answer_to_waiting_input=True,
        )
    assert resumed.run_id == first.run_id and resumed.metadata["xiaox_runtime"]["thread_id"] == thread_id
    assert resumed.metadata["runtime_interactive_budget"] == first.metadata["runtime_interactive_budget"]
    assert len(requests) == len(resumed.llm_calls) == 9
    _assert_single_dispatcher(requests)
    for index, expected in enumerate(("Process exited with code 0", "M report.txt", "verified")):
        assert expected in output(index), (commands[index], output(index))
    reply = output(6)
    assert "verified" in reply and "Process exited with code 0" in reply, reply
    assert "read-denied" in reply and "sentinel-contents" not in reply, reply
    # Linux bwrap may create a private namesake in its empty tmpfs root.
    assert outside.read_text() == "sentinel-contents", reply
    if "write-denied" not in reply:
        assert gateway.sys.platform == "linux" and "isolated-write" in reply and "tmpfs" in reply, reply
    assert "network-denied" in reply and connections == [True], reply
    assert sum(
        e["method"] == "item/completed" and e["payload"]["item"]["type"] == "fileChange"
        for e in events
    ) == 1
    assert report.read_text() == "verified\n"
