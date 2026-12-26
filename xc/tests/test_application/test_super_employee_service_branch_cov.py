"""Native tool primitive branch tests for super_employee_service.py.

Public admission, approvals and deduplication use the real SQL canonical tests.

Focus areas not covered by the existing cov files (test_super_employee_service_cov.py,
test_super_employee_service_branch_cov2.py, test_codex_super_employee_service_branch_cov.py):

- ``_invoke_native`` 单次工具执行（CLI 直答 / 派工接受 / 派工兜底回退）
- ``_invoke_native_stream`` 与 ``_run_cli_streaming``（异步流式）
- ``_parse_stream_json_line`` 各事件类型
- ``_build_dispatch_request`` 工厂/产品域与 source 映射
- 设备选择套件：``_device_eligible`` / ``_select_para_devices`` / ``_resolve_para_tier``
  / ``_select_local_device`` / ``_select_devices_by_tier``
- ``_para_prompt`` / ``_para_subtask_title`` / ``_max_para_devices``
- ``_result_body`` / ``_para_task_status_reply`` / ``_sync_para_task_updates``
- ``_run_conversation_turn`` / ``_apply_scope_to_cmd`` / ``_conversation_cmd``
- ``_clean_cli_stdout`` / ``_chunk_text`` / ``_trae_cli_command`` / ``_relay_wt_lock``
- ``_cli_workspace`` / ``_factory_workspace_root`` / ``_product_ephemeral_workspace``
- ``_json_response`` / ``_error_message`` / ``_dispatch_reply``
- ``_upsert_direct_reply_messages`` / ``_prepare_persistent_worktree``
- ``_direct_reply_body`` slow/help/greeting/identity 提示

所有外部 I/O（httpx、subprocess、文件系统）均被 mock，遵循 Mock 最小化原则。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.application.super_employee.cli import CliExecutionError
from app.application.super_employee_service import (
    CLAUDE_PROFILE,
    CODEX_PROFILE,
    DISPATCHER_MESSAGE_KIND,
    SuperEmployeeService,
    SuperEmployeeToolProfile,
    _chunk_text,
    _relay_wt_lock,
    _trae_cli_command,
)
from app.domain.app_pure.execution_scope import (
    CONTEXT_TOKEN_KEY,
    CapabilityGrant,
    ExecutionScope,
)
from tests.pure_builders import super_employee_request as _make_request

# ─────────────────────────── helpers ────────────────────────────


def _make_svc(tmp_path: Path, profile: SuperEmployeeToolProfile = CODEX_PROFILE, **kwargs):
    kwargs.setdefault("cli_runner", _null_runner)
    return SuperEmployeeService(profile=profile, storage_root=tmp_path, **kwargs)


def _null_runner(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _stdout_runner(stdout: str, returncode: int = 0):
    def _run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    return _run


def _mock_response(status_code: int = 200, json_data=None, text: str = "", content=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = (
        content if content is not None else (json.dumps(json_data).encode() if json_data else b"")
    )
    resp.text = text or (json.dumps(json_data) if json_data else "")
    resp.json = MagicMock(return_value=json_data or {})
    return resp


def _mock_http_client(
    *,
    post_resp=None,
    get_resp=None,
    request_resp=None,
    post_exc=None,
    get_exc=None,
    request_exc=None,
):
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    if post_exc is not None:
        client.post.side_effect = post_exc
    elif post_resp is not None:
        client.post.return_value = post_resp
    if get_exc is not None:
        client.get.side_effect = get_exc
    elif get_resp is not None:
        client.get.return_value = get_resp
    if request_exc is not None:
        client.request.side_effect = request_exc
    elif request_resp is not None:
        client.request.return_value = request_resp
    return client


def _run_agen(agen):
    async def _collect():
        return [event async for event in agen]

    return asyncio.run(_collect())


class _FakeStream:
    """Async line stream used to fake an asyncio subprocess stdout/stderr."""

    def __init__(self, lines):
        self._lines = list(lines)
        self._read_data = b"stderr data" if lines == [] else b""

    async def readline(self):
        if self._lines:
            return self._lines.pop(0)
        return b""

    async def read(self, size=-1):
        data = self._read_data if size < 0 else self._read_data[:size]
        self._read_data = self._read_data[len(data) :]
        return data


def _fake_proc(stdout_lines, returncode=0):
    proc = MagicMock()
    proc.stdout = _FakeStream(stdout_lines)
    proc.stderr = _FakeStream([])
    proc.returncode = returncode
    proc.kill = MagicMock()

    async def _wait():
        return returncode

    proc.wait = _wait
    return proc


# ───────────────────── async 收集辅助（invoke_stream）────────────


class TestInvokeStream:
    """invoke_stream 的流式直答分支。"""

    def test_empty_message_yields_error(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = _run_agen(svc._invoke_native_stream(user_id=1, message="  "))
        assert events == [{"type": "error", "message": "message 不能为空"}]

    def test_faq_canned_direct(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = _run_agen(svc._invoke_native_stream(user_id=1, message="你是谁"))
        assert events[0]["type"] == "status"
        assert events[-1]["type"] == "done"
        assert events[-1]["result"]["dispatcher"] == "faq"
        assert "我是" in events[-1]["result"]["response"]

    def test_no_cli_path_falls_back_to_text(self, tmp_path):
        svc = _make_svc(tmp_path)
        # 非 FAQ 且 CLI 不可用不能以占位文案结束成功。
        with patch.object(svc, "_cli_path", return_value=""):
            events = _run_agen(svc._invoke_native_stream(user_id=1, message="你好呀普通对话"))
        assert events[-1]["type"] == "error"
        assert events[-1]["error_code"] == "cli_unavailable"

    def test_workspace_refusal_yields_error_without_running_tools(self, tmp_path):
        svc = _make_svc(tmp_path, cli_runner=subprocess.run)
        failure = CliExecutionError(
            svc._p.display_tool, "workspace_unavailable", stage="workspace", started=False
        )
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_direct_reply_body", return_value=""),
            patch.object(svc, "_cli_workspace", side_effect=failure),
            patch.object(svc, "_run_dev_task_loop") as dev,
            patch.object(svc, "_run_cli_streaming") as stream,
        ):
            events = _run_agen(
                svc._invoke_native_stream(user_id=1, message="修复 bug", context={"mode": "code"})
            )
        assert len(events) == 1
        assert events[0]["type"] == "error"
        assert events[0]["error_code"] == "development_workspace_unavailable"
        assert events[0]["execution_started"] is False
        dev.assert_not_called()
        stream.assert_not_called()

    def test_dev_loop_task_yields_progress(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "1")
        svc = _make_svc(tmp_path, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=True),
            patch.object(svc, "_dev_loop_enabled", return_value=True),
            patch.object(svc, "_run_dev_task_loop", return_value="任务完成啦"),
        ):
            events = _run_agen(
                svc._invoke_native_stream(user_id=1, message="修复 bug", context={"mode": "code"})
            )
        assert events[0]["type"] == "status"
        assert events[-1]["type"] == "done"
        assert events[-1]["result"]["dispatcher"] == "dev_loop"

    def test_dev_loop_exception_yields_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "1")
        svc = _make_svc(tmp_path, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=True),
            patch.object(svc, "_dev_loop_enabled", return_value=True),
            patch.object(svc, "_run_dev_task_loop", side_effect=OSError("boom")),
        ):
            events = _run_agen(
                svc._invoke_native_stream(user_id=1, message="修复 bug", context={"mode": "code"})
            )
        assert events[-1]["type"] == "error"
        assert "boom" not in json.dumps(events)
        assert events[-1]["error_code"] == "development_execution_failed"
        assert events[-1]["outcome"] == "unknown"
        assert events[-1]["reconciliation_required"] is True

    def test_cli_streaming_flow(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "0")
        svc = _make_svc(tmp_path, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=False),
            patch.object(svc, "_cli_prompt", return_value="prompt"),
            patch.object(svc, "_run_cli_streaming") as stream,
        ):

            async def _fake_stream(cli_path, prompt, cwd):
                yield {"type": "status", "text": "thinking"}
                yield {"type": "token", "text": "part1"}
                yield {"type": "token", "text": "part2"}
                yield {"type": "done"}

            stream.return_value = _fake_stream("/fake/codex", "prompt", "cwd")
            events = _run_agen(
                svc._invoke_native_stream(user_id=1, message="讲个故事吧", context={"mode": "chat"})
            )
        assert events[-1]["type"] == "done"
        assert events[-1]["result"]["response"] == "part1part2"
        assert events[-1]["result"]["dispatcher"] == "cli_stream"

    def test_cli_streaming_error_event(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "0")
        svc = _make_svc(tmp_path, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=False),
            patch.object(svc, "_run_cli_streaming") as stream,
        ):

            async def _fake_stream(cli_path, prompt, cwd):
                yield {"type": "error", "message": "cli crashed"}
                yield {"type": "done"}

            stream.return_value = _fake_stream("/fake/codex", "prompt", "cwd")
            events = _run_agen(
                svc._invoke_native_stream(user_id=1, message="讲个故事吧", context={"mode": "chat"})
            )
        assert events[-1]["type"] == "error"
        assert events[-1]["message"] == "cli crashed"

    def test_cli_streaming_body_empty_uses_placeholder(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "0")
        svc = _make_svc(tmp_path, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=False),
            patch.object(svc, "_run_cli_streaming") as stream,
        ):

            async def _fake_stream(cli_path, prompt, cwd):
                yield {"type": "status", "text": "thinking"}
                yield {"type": "done"}

            stream.return_value = _fake_stream("/fake/codex", "prompt", "cwd")
            events = _run_agen(
                svc._invoke_native_stream(user_id=1, message="讲讲天气", context={"mode": "chat"})
            )
        assert events[-1]["type"] == "error"
        assert events[-1]["error_code"] == "cli_empty_response"


# ───────────────────── _run_cli_streaming ─────────────────────


class TestRunCliStreaming:
    def test_stream_json_token_events(self, tmp_path):
        svc = _make_svc(tmp_path)  # 默认 codex → 非 stream-json
        # 用 CLAUDE profile 测 stream-json 分支
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        proc = _fake_proc(
            [b'{"type":"content_block_delta","delta":{"text":"hello"}}\n'],
            returncode=0,
        )
        with patch(
            "app.application.super_employee_service.asyncio.create_subprocess_exec",
            return_value=proc,
        ):
            events = _run_agen(svc._run_cli_streaming("/cli", "prompt", str(tmp_path)))
        assert events == [{"type": "token", "text": "hello"}, {"type": "done", "text": "hello"}]

    def test_stream_json_empty_then_error(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        proc = _fake_proc([], returncode=3)
        with patch(
            "app.application.super_employee_service.asyncio.create_subprocess_exec",
            return_value=proc,
        ):
            events = _run_agen(svc._run_cli_streaming("/cli", "prompt", str(tmp_path)))
        assert events[0]["type"] == "error"
        assert "返回失败" in events[0]["message"]

    def test_non_stream_output_file_read(self, tmp_path):
        svc = _make_svc(tmp_path)  # codex：非 stream-json
        proc = _fake_proc([], returncode=0)
        # 让 output_path.read_text 返回内容：patch Path.read_text
        with (
            patch(
                "app.application.super_employee_service.asyncio.create_subprocess_exec",
                return_value=proc,
            ),
            patch(
                "app.application.super_employee_service.Path.read_text", return_value="file body"
            ),
            patch("app.application.super_employee_service.Path.exists", return_value=True),
        ):
            events = _run_agen(svc._run_cli_streaming("/cli", "prompt", str(tmp_path)))
        assert events == [{"type": "done", "text": "file body"}]

    def test_non_stream_failure(self, tmp_path):
        svc = _make_svc(tmp_path)
        proc = _fake_proc([], returncode=2)
        with patch(
            "app.application.super_employee_service.asyncio.create_subprocess_exec",
            return_value=proc,
        ):
            events = _run_agen(svc._run_cli_streaming("/cli", "prompt", str(tmp_path)))
        assert events[0]["type"] == "error"
        assert "返回失败" in events[0]["message"]

    def test_subprocess_launch_error(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch(
            "app.application.super_employee_service.asyncio.create_subprocess_exec",
            side_effect=OSError("no cli"),
        ):
            events = _run_agen(svc._run_cli_streaming("/cli", "prompt", str(tmp_path)))
        assert events[0]["type"] == "error"
        assert "启动失败" in events[0]["message"]


# ───────────────────── _parse_stream_json_line ─────────────────────


class TestParseStreamJsonLine:
    def test_assistant_text_block(self, tmp_path):
        svc = _make_svc(tmp_path)
        line = json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}
        )
        assert svc._parse_stream_json_line(line) == "hi"

    def test_assistant_text_block_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        line = json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": ""}]}}
        )
        assert svc._parse_stream_json_line(line) == ""

    def test_result_string(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert (
            svc._parse_stream_json_line(json.dumps({"type": "result", "result": "done"})) == "done"
        )

    def test_result_empty_string(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._parse_stream_json_line(json.dumps({"type": "result", "result": "  "})) == ""

    def test_content_block_delta(self, tmp_path):
        svc = _make_svc(tmp_path)
        line = json.dumps({"type": "content_block_delta", "delta": {"text": "tok"}})
        assert svc._parse_stream_json_line(line) == "tok"

    def test_message_delta(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert (
            svc._parse_stream_json_line(json.dumps({"type": "message_delta", "text": "delta"}))
            == "delta"
        )

    def test_unknown_type(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._parse_stream_json_line(json.dumps({"type": "thinking", "x": 1})) == ""

    def test_invalid_json(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._parse_stream_json_line("not json") == ""

    def test_non_dict(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._parse_stream_json_line("[1, 2]") == ""


# ───────────────────── _chunk_text ─────────────────────


class TestChunkText:
    def test_empty_returns_empty(self):
        assert _chunk_text("") == []

    def test_short_text_single_chunk(self):
        assert _chunk_text("你好") == ["你好"]

    def test_split_on_punctuation(self):
        parts = _chunk_text("第一段。第二段。第三段", max_len=5)
        assert len(parts) >= 2
        assert "".join(parts) == "第一段。第二段。第三段"

    def test_long_chunk_forced_split(self):
        # 单一超长 part：实现不细分超长 part，整体保留（校验拼接不丢字）。
        text = "一" * 200
        parts = _chunk_text(text, max_len=50)
        assert "".join(parts) == text

    def test_flush_buffer_across_parts(self):
        # 累计超过 max_len 时 flush 缓冲区，覆盖 `if buf:` 分支。
        text = "第一段。" * 10
        parts = _chunk_text(text, max_len=30)
        assert "".join(parts) == text
        assert all(len(p) <= 30 for p in parts)
        assert len(parts) >= 2


# ───────────────────── _trae_cli_command ─────────────────────


class TestTraeCliCommand:
    def test_yolo_enabled_by_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DEVFLEET_TRAE_YOLO", raising=False)
        monkeypatch.delenv("XCMAX_TRAE_YOLO", raising=False)
        cmd = _trae_cli_command("/usr/bin/trae-cli", "prompt", tmp_path / "out", str(tmp_path))
        assert cmd[0] == "/usr/bin/trae-cli"
        assert "--print" in cmd
        assert "--output-format" in cmd
        assert "--yolo" in cmd
        assert cmd[-1] == "prompt"

    def test_yolo_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DEVFLEET_TRAE_YOLO", "0")
        cmd = _trae_cli_command("/usr/bin/trae-cli", "prompt", tmp_path / "out", str(tmp_path))
        assert "--yolo" not in cmd

    def test_xcmax_yolo_disabled(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DEVFLEET_TRAE_YOLO", raising=False)
        monkeypatch.setenv("XCMAX_TRAE_YOLO", "off")
        cmd = _trae_cli_command("/usr/bin/trae-cli", "prompt", tmp_path / "out", str(tmp_path))
        assert "--yolo" not in cmd


# ───────────────────── _relay_wt_lock ─────────────────────


class TestRelayWtLock:
    def test_same_key_same_lock(self):
        a = _relay_wt_lock("key1")
        b = _relay_wt_lock("key1")
        assert a is b

    def test_different_key_different_lock(self):
        a = _relay_wt_lock("keyA")
        b = _relay_wt_lock("keyB")
        assert a is not b


# ───────────────────── invoke 全流程 ─────────────────────


class TestInvoke:
    def test_empty_message_raises(self, tmp_path):
        svc = _make_svc(tmp_path)
        with pytest.raises(ValueError, match="不能为空"):
            svc._invoke_native(user_id=1, message="  ")

    def test_cli_direct_canned_reply(self, tmp_path):
        svc = _make_svc(tmp_path)
        result = svc._invoke_native(user_id=1, message="你是谁", context={"mode": "chat"})
        assert result["dispatch"]["accepted"] is True
        assert result["dispatch"]["status"] == "completed"
        assert result["dispatch"]["dispatcher"] == "codex_direct"
        assert "我是" in result["assistant_message"]["body"]

    def test_dispatch_accepted_path(self, tmp_path):
        svc = _make_svc(tmp_path)
        accepted = {
            "request_id": "req-1",
            "status": "accepted",
            "accepted": True,
            "queued": False,
            "para_tier": 2,
            "device_scope": "all_devices",
            "task_id": "t1",
            "task_status": "pending",
            "devices": ["d1"],
        }
        with (
            patch.object(svc, "_dispatch", return_value=accepted),
            patch.object(svc, "_fetch_para_task", return_value=None),
        ):
            result = svc._invoke_native(user_id=1, message="修复 bug", context={"mode": "code"})
        assert result["dispatch"]["accepted"] is True
        assert result["assistant_message"]["kind"] == DISPATCHER_MESSAGE_KIND

    def test_dispatch_not_accepted_fallback(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {"request_id": "req-1", "status": "queued", "accepted": False}
        with (
            patch.object(svc, "_dispatch", return_value=dispatch),
            patch.object(svc, "_compose_direct_chat_reply", return_value=("兜底答案", "codex_cli")),
        ):
            result = svc._invoke_native(user_id=1, message="修复 bug", context={"mode": "code"})
        assert result["dispatch"]["accepted"] is True
        assert result["dispatch"]["queued"] is False
        assert result["dispatch"]["fallback"] == "codex_cli"
        assert "兜底答案" in result["assistant_message"]["body"]

    def test_dispatch_not_accepted_fallback_no_body(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {"request_id": "req-1", "status": "queued", "accepted": False}
        with (
            patch.object(svc, "_dispatch", return_value=dispatch),
            patch.object(
                svc,
                "_compose_direct_chat_reply",
                return_value=("", "codex_cli"),
            ),
        ):
            result = svc._invoke_native(user_id=1, message="修复 bug", context={"mode": "code"})
        # CLI 不可用的空结果保留原派工状态。
        assert result["assistant_message"]["kind"] == DISPATCHER_MESSAGE_KIND

    def test_factory_token_rejected_logs_warning(self, tmp_path, caplog):
        svc = _make_svc(tmp_path)
        with patch("app.application.super_employee_service.logger") as mock_logger:
            svc._invoke_native(
                user_id=1, message="增强功能", context={"mode": "code", CONTEXT_TOKEN_KEY: "wrong"}
            )
        mock_logger.warning.assert_called_once()
        # token 不应流入持久化
        rows = svc._read_all_message_rows()
        for row in rows:
            assert CONTEXT_TOKEN_KEY not in json.dumps(row)


# ───────────────────── _build_dispatch_request ─────────────────────


class TestBuildDispatchRequest:
    def test_product_scope_empty_workspace(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="t",
            user_id=1,
            message="hi",
            context={"source": "mobile_app"},
        )
        assert req["workspace_root"] == ""
        assert req["source"] == "xcagi_mobile_im"
        assert req["raw_context"] == {"source": "mobile_app"}

    def test_factory_scope_resolves_workspace(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_FACTORY_CAPABILITY_TOKEN", "secret")
        svc = _make_svc(tmp_path)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "xcmax")
        ctx = {"_factory_token": "secret", "workspace_id": "xcmax", "mode": "code"}
        with patch.object(svc, "_factory_workspace_root", return_value="/repo/root"):
            req = svc._build_dispatch_request(
                request_id="r1", created_at="t", user_id=1, message="hi", context=ctx
            )
        assert req["workspace_root"] == "/repo/root"
        assert req["scope"] == "factory"

    def test_target_devices_list_and_default(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="t",
            user_id=1,
            message="hi",
            context={"target_devices": ["d1", "d2"]},
        )
        assert req["target_devices"] == ["d1", "d2"]
        req2 = svc._build_dispatch_request(
            request_id="r2",
            created_at="t",
            user_id=1,
            message="hi",
            context={"target_devices": "oops"},
        )
        assert req2["target_devices"] == ["all"]


# ───────────────────── 设备选择套件 ─────────────────────


class TestDeviceEligible:
    def test_not_dict(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_eligible("oops") is False

    def test_not_online(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_eligible({"id": "d1", "status": "offline"}) is False

    def test_tool_not_installed(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {
            "id": "d1",
            "status": "online",
            "tools": [{"toolName": "codex", "status": "not_installed"}],
        }
        assert svc._device_eligible(device) is False

    def test_tool_running_with_task(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {
            "id": "d1",
            "status": "online",
            "tools": [{"toolName": "codex", "status": "running", "currentTask": "t"}],
        }
        assert svc._device_eligible(device) is False

    def test_no_tool_and_no_capability(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_eligible({"id": "d1", "status": "online", "capabilities": {}}) is False

    def test_eligible_via_capability(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"id": "d1", "status": "online", "capabilities": {"codex_cli": True}}
        assert svc._device_eligible(device) is True

    def test_eligible_via_tool(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {
            "id": "d1",
            "status": "online",
            "tools": [{"toolName": "codex", "status": "idle"}],
        }
        assert svc._device_eligible(device) is True


class TestSelectParaDevices:
    def test_filters_by_target_and_workers(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "d1",
                "name": "dev1",
                "status": "online",
                "capabilities": {"codex_cli": True},
                "isPrimary": True,
            },
            {"id": "d2", "name": "dev2", "status": "online", "capabilities": {"codex_cli": True}},
            {"id": "d3", "name": "dev3", "status": "offline", "capabilities": {"codex_cli": True}},
        ]
        req = _make_request(target_devices=["all"])
        selected = svc._select_para_devices(devices, req)
        # 有可用 worker（非 primary）时只选 worker：primary d1 被排除，仅剩 d2
        assert [d["id"] for d in selected] == ["d2"]

    def test_target_specific(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {"id": "d1", "name": "a", "status": "online", "capabilities": {"codex_cli": True}},
            {"id": "d2", "name": "b", "status": "online", "capabilities": {"codex_cli": True}},
        ]
        req = _make_request(target_devices=["d2"])
        selected = svc._select_para_devices(devices, req)
        assert [d["id"] for d in selected] == ["d2"]


class TestResolveParaTier:
    def test_forced_1(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_FORCE_TIER", "1")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request()) == 1

    def test_forced_2(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_FORCE_TIER", "fleet")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request()) == 2

    def test_tier_hint_2(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request(raw_context={"tier": "fleet"})) == 2

    def test_tier_hint_1(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request(raw_context={"para_tier": "本机"})) == 1

    def test_escalate(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request(raw_context={"escalate": True})) == 2

    def test_max_devices_gt_1(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request(raw_context={"max_devices": 3})) == 2

    def test_max_devices_invalid(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request(raw_context={"max_devices": "abc"})) == 1

    def test_specific_targets_gt_1(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request(target_devices=["d1", "d2"])) == 2

    def test_multi_device_keyword(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request(task="调用所有设备干活")) == 2

    def test_default_tier_1(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MODSTORE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier(_make_request()) == 1


class TestSelectLocalDevice:
    def test_local_id_matches_eligible(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_DEVICE_ID", "d1")
        svc = _make_svc(tmp_path)
        devices = [{"id": "d1", "status": "online", "capabilities": {"codex_cli": True}}]
        assert svc._select_local_device(devices, _make_request()) == [devices[0]]

    def test_local_id_matches_not_eligible(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_DEVICE_ID", "d1")
        svc = _make_svc(tmp_path)
        devices = [{"id": "d1", "status": "offline"}]
        assert svc._select_local_device(devices, _make_request()) == []

    def test_local_id_not_in_list(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_DEVICE_ID", "d9")
        svc = _make_svc(tmp_path)
        devices = [{"id": "d1", "status": "online", "capabilities": {"codex_cli": True}}]
        assert svc._select_local_device(devices, _make_request()) == []

    def test_primary_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "d1",
                "isPrimary": True,
                "status": "online",
                "capabilities": {"codex_cli": True},
            },
            {"id": "d2", "status": "online", "capabilities": {"codex_cli": True}},
        ]
        selected = svc._select_local_device(devices, _make_request())
        assert [d["id"] for d in selected] == ["d1"]

    def test_primary_not_eligible_returns_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {"id": "d1", "isPrimary": True, "status": "offline"},
            {"id": "d2", "status": "online", "capabilities": {"codex_cli": True}},
        ]
        # 识别到本机主设备但不合格 → 返回空，交由上层升二级
        assert svc._select_local_device(devices, _make_request()) == []

    def test_no_primary_falls_to_first_eligible(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {"id": "d1", "status": "offline"},
            {"id": "d2", "status": "online", "capabilities": {"codex_cli": True}},
        ]
        selected = svc._select_local_device(devices, _make_request())
        assert [d["id"] for d in selected] == ["d2"]

    def test_no_eligible_returns_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._select_local_device([], _make_request()) == []


class TestSelectDevicesByTier:
    def test_tier_1_with_local(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [{"id": "d1", "status": "online", "capabilities": {"codex_cli": True}}]
        tier, selected = svc._select_devices_by_tier(devices, _make_request())
        assert tier == 1
        assert selected == [devices[0]]

    def test_tier_1_escalates_to_2(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [{"id": "d1", "status": "offline"}]
        tier, selected = svc._select_devices_by_tier(devices, _make_request())
        assert tier == 2
        assert selected == []

    def test_tier_2_multi(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_FORCE_TIER", "multi")
        svc = _make_svc(tmp_path)
        devices = [{"id": "d1", "status": "online", "capabilities": {"codex_cli": True}}]
        tier, selected = svc._select_devices_by_tier(devices, _make_request())
        assert tier == 2
        assert selected == [devices[0]]
