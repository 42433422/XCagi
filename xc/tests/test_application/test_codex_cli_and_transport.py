from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.application.super_employee.para import ParaRemoteError
from tests.test_application.test_codex_super_employee_service_branch_cov import (
    _fake_http_factory,
    _make_svc,
)

# ─────────────── _fetch_para_task 错误分支 ───────────────────────


class TestFetchParaTaskErrors:
    """_fetch_para_task 的各类错误分支。

    签名: _fetch_para_task(self, task_id: str) -> dict | None
    """

    def test_returns_none_when_no_api_url(self, tmp_path, monkeypatch):
        """无 API URL（设为 disabled）时返回 None。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        monkeypatch.setenv("MODSTORE_PARA_API_URL", "disabled")
        monkeypatch.setenv("DEVFLEET_API_URL", "disabled")
        svc = _make_svc(tmp_path)
        assert svc._fetch_para_task("task1") is None

    def test_returns_none_when_empty_task_id(self, tmp_path, monkeypatch):
        """空 task_id 时返回 None。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        svc = _make_svc(tmp_path, http_client_factory=_fake_http_factory(200, {"task": {}}))
        assert svc._fetch_para_task("") is None

    def test_returns_none_on_http_error(self, tmp_path, monkeypatch):
        """HTTPError（client.request 直接抛出）时返回 None。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")

        def factory():
            client = MagicMock(spec=httpx.Client)
            client.__enter__ = lambda s: s
            client.__exit__ = MagicMock(return_value=False)
            client.request.side_effect = httpx.HTTPError("server error")
            return client

        svc = _make_svc(tmp_path, http_client_factory=factory)
        assert svc._fetch_para_task("task1") is None

    def test_returns_none_on_value_error(self, tmp_path, monkeypatch):
        """ValueError（JSON 解析失败）时返回 None。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")

        def factory():
            client = MagicMock(spec=httpx.Client)
            client.__enter__ = lambda s: s
            client.__exit__ = MagicMock(return_value=False)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.side_effect = ValueError("not json")
            resp.text = "not json"
            resp.content = b"not json"
            client.request.return_value = resp
            return client

        svc = _make_svc(tmp_path, http_client_factory=factory)
        assert svc._fetch_para_task("task1") is None

    def test_returns_none_on_key_error(self, tmp_path, monkeypatch):
        """响应缺 task 键时返回 None。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        svc = _make_svc(tmp_path, http_client_factory=_fake_http_factory(200, {"other": {}}))
        assert svc._fetch_para_task("task1") is None

    def test_returns_none_on_type_error(self, tmp_path, monkeypatch):
        """响应非 dict 时返回 None。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")

        def factory():
            client = MagicMock(spec=httpx.Client)
            client.__enter__ = lambda s: s
            client.__exit__ = MagicMock(return_value=False)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = "not a dict"
            resp.text = "not a dict"
            resp.content = b"not a dict"
            client.request.return_value = resp
            return client

        svc = _make_svc(tmp_path, http_client_factory=factory)
        assert svc._fetch_para_task("task1") is None

    def test_returns_task_on_success(self, tmp_path, monkeypatch):
        """正常响应返回 task dict。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")
        task_data = {"id": "task1", "status": "running", "subtasks": []}
        svc = _make_svc(tmp_path, http_client_factory=_fake_http_factory(200, {"task": task_data}))
        result = svc._fetch_para_task("task1")
        assert result is not None
        assert result["id"] == "task1"


# ─────────────── _dispatch_to_para 异常分支 ──────────────────────


class TestDispatchToParaExceptions:
    """_dispatch_to_para 的各类异常分支。

    签名: _dispatch_to_para(self, request: dict) -> tuple[dict | None, str]
    """

    def test_disabled_url_returns_none_reason(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        svc = _make_svc(tmp_path)
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "2025"})
        assert result is None
        assert "disabled" in reason

    def test_health_check_failure(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        svc = _make_svc(tmp_path, http_client_factory=_fake_http_factory(503, {}))
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is None
        assert "unhealthy" in reason or "503" in reason

    def test_timeout_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        svc = _make_svc(
            tmp_path, http_client_factory=_fake_http_factory(exc=httpx.TimeoutException("timeout"))
        )
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is None
        assert "unreachable" in reason or "timeout" in reason

    def test_network_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        svc = _make_svc(
            tmp_path, http_client_factory=_fake_http_factory(exc=httpx.NetworkError("net"))
        )
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is None
        assert "unreachable" in reason

    def test_connect_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        svc = _make_svc(
            tmp_path, http_client_factory=_fake_http_factory(exc=httpx.ConnectError("conn"))
        )
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is None
        assert "unreachable" in reason

    @pytest.mark.parametrize("error_type", [OSError, httpx.RemoteProtocolError, ParaRemoteError])
    def test_generic_exception(self, tmp_path, monkeypatch, error_type):
        """可恢复的外部调用故障写入 outbox（返回 dict 而非 None）。"""
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        svc = _make_svc(tmp_path, http_client_factory=_fake_http_factory(exc=error_type("boom")))
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is not None
        assert result["accepted"] is False
        assert result["status"] == "dispatch_error"
        assert "boom" in reason

    def test_programming_exception_propagates_unchanged(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        error = RuntimeError("boom")
        svc = _make_svc(tmp_path, http_client_factory=_fake_http_factory(exc=error))
        with pytest.raises(RuntimeError) as raised:
            svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert raised.value is error

    @pytest.mark.parametrize("failure_type", [RuntimeError, TypeError])
    def test_programming_failure_propagates_without_dispatch_receipt(
        self, tmp_path, monkeypatch, failure_type
    ):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        error = failure_type("invalid internal contract")
        svc = _make_svc(tmp_path, http_client_factory=_fake_http_factory(exc=error))
        outbox = MagicMock()
        monkeypatch.setattr(svc._dispatching, "_outbox", outbox)
        request = {"request_id": "r1", "created_at": "t"}
        with pytest.raises(failure_type) as caught:
            svc._dispatch_to_para(request)
        assert caught.value is error
        assert request == {"request_id": "r1", "created_at": "t"}
        outbox.assert_not_called()


# ─────────────── _parse_claude_stream_json 边界 ──────────────────


class TestParseClaudeStreamJsonBoundary:
    """_parse_claude_stream_json 的事件解析。

    签名: _parse_claude_stream_json(self, out: str) -> str
    """

    def test_result_event(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"result","result":"final answer"}\n'
        result = svc._parse_claude_stream_json(events)
        assert "final answer" in result

    def test_assistant_text_event(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"assistant","message":{"content":[{"type":"text","text":"hello"}]}}\n'
        result = svc._parse_claude_stream_json(events)
        assert "hello" in result

    def test_non_dict_message(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"assistant","message":"not dict"}\n'
        result = svc._parse_claude_stream_json(events)
        assert isinstance(result, str)

    def test_empty_content(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"assistant","message":{"content":[]}}\n'
        result = svc._parse_claude_stream_json(events)
        assert isinstance(result, str)

    def test_non_text_block(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"bash"}]}}\n'
        result = svc._parse_claude_stream_json(events)
        assert isinstance(result, str)

    def test_non_json_line(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = "not json line\n"
        result = svc._parse_claude_stream_json(events)
        assert isinstance(result, str)

    def test_non_dict_line(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '"string line"\n42\n'
        result = svc._parse_claude_stream_json(events)
        assert isinstance(result, str)

    def test_unknown_type(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"unknown","data":"x"}\n'
        result = svc._parse_claude_stream_json(events)
        assert isinstance(result, str)

    def test_priority_result_over_assistant(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = (
            '{"type":"assistant","message":{"content":[{"type":"text","text":"partial"}]}}\n'
            '{"type":"result","result":"final"}\n'
        )
        result = svc._parse_claude_stream_json(events)
        assert "final" in result

    def test_empty_input(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._parse_claude_stream_json("") == ""


# ─────────────── _parse_stream_json_full ─────────────────────────


class TestParseStreamJsonFullBoundary:
    """_parse_stream_json_full 的 session_id 提取。

    签名: _parse_stream_json_full(self, out: str) -> tuple[str, str]
    """

    def test_extracts_session_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"system","session_id":"sess123"}\n'
        text, session_id = svc._parse_stream_json_full(events)
        assert session_id == "sess123"

    def test_no_session_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = '{"type":"result","result":"answer"}\n'
        text, session_id = svc._parse_stream_json_full(events)
        assert session_id == ""

    def test_multiple_events(self, tmp_path):
        svc = _make_svc(tmp_path)
        events = (
            '{"type":"assistant","message":{"content":[{"type":"text","text":"a"}]}}\n'
            '{"type":"system","session_id":"sess456"}\n'
        )
        text, session_id = svc._parse_stream_json_full(events)
        assert session_id == "sess456"


# ─────────────── _json_response / _error_message ─────────────────


class TestJsonResponseAndErrorBoundary:
    """_json_response 和 _error_message 的边界。

    签名:
      _json_response(self, resp: httpx.Response) -> dict
      _error_message(self, body: dict, fallback: str) -> str
    """

    def test_json_response_valid(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.status_code = 200
        resp.text = '{"ok": true}'
        resp.content = b'{"ok": true}'
        resp.json.return_value = {"ok": True}
        result = svc._json_response(resp)
        assert result == {"ok": True}

    def test_json_response_invalid_json(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "not json"
        resp.content = b"not json"
        resp.json.side_effect = ValueError("not json")
        result = svc._json_response(resp)
        # JSON 解析失败时返回 {"raw": resp.text[:1000]}
        assert result == {"raw": "not json"}

    def test_json_response_empty_content(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.status_code = 200
        resp.text = ""
        resp.content = b""
        resp.json.side_effect = ValueError("empty")
        result = svc._json_response(resp)
        assert result == {}

    def test_error_message_with_error_field(self, tmp_path):
        svc = _make_svc(tmp_path)
        msg = svc._error_message({"error": "server error"}, "fallback")
        assert "server error" in msg

    def test_error_message_with_message_field(self, tmp_path):
        svc = _make_svc(tmp_path)
        msg = svc._error_message({"message": "something failed"}, "fallback")
        assert "something failed" in msg

    def test_error_message_fallback(self, tmp_path):
        svc = _make_svc(tmp_path)
        msg = svc._error_message({}, "fallback message")
        assert "fallback" in msg


# ─────────────── _local_device_id 边界 ───────────────────────────


class TestLocalDeviceIdBoundary:
    """_local_device_id 的环境变量解析。

    签名: _local_device_id(self) -> str
    """

    def test_super_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "dev-local")
        svc = _make_svc(tmp_path)
        assert svc._local_device_id() == "dev-local"

    def test_modstore_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", raising=False)
        monkeypatch.setenv("MODSTORE_PARA_DEVICE_ID", "dev-mod")
        svc = _make_svc(tmp_path)
        assert svc._local_device_id() == "dev-mod"

    def test_devfleet_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_DEVICE_ID", raising=False)
        monkeypatch.setenv("DEVFLEET_DEVICE_ID", "dev-fleet")
        svc = _make_svc(tmp_path)
        assert svc._local_device_id() == "dev-fleet"

    def test_no_env_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_DEVICE_ID", raising=False)
        monkeypatch.delenv("DEVFLEET_DEVICE_ID", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._local_device_id() == ""

    def test_whitespace_env_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "   ")
        svc = _make_svc(tmp_path)
        assert svc._local_device_id() == ""


# ─────────────── _para_api_url 边界 ──────────────────────────────


class TestParaApiUrlBoundary:
    """_para_api_url 的环境变量解析。

    签名: _para_api_url(self) -> str
    """

    def test_super_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://super")
        svc = _make_svc(tmp_path)
        assert svc._para_api_url() == "http://super"

    def test_modstore_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", raising=False)
        monkeypatch.setenv("MODSTORE_PARA_API_URL", "http://modstore")
        svc = _make_svc(tmp_path)
        assert svc._para_api_url() == "http://modstore"

    def test_devfleet_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_API_URL", raising=False)
        monkeypatch.setenv("DEVFLEET_API_URL", "http://devfleet")
        svc = _make_svc(tmp_path)
        assert svc._para_api_url() == "http://devfleet"

    def test_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_API_URL", raising=False)
        monkeypatch.delenv("DEVFLEET_API_URL", raising=False)
        svc = _make_svc(tmp_path)
        result = svc._para_api_url()
        assert isinstance(result, str)

    def test_disabled_values(self, tmp_path, monkeypatch):
        # 这些值会被识别为"禁用"，返回空字符串
        for val in ("disabled", "off", "none", "0", "false"):
            monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", val)
            # 同时屏蔽后续 fallback
            monkeypatch.delenv("MODSTORE_PARA_API_URL", raising=False)
            monkeypatch.delenv("DEVFLEET_API_URL", raising=False)
            svc = _make_svc(tmp_path)
            assert svc._para_api_url() == "", f"value={val!r} should disable para api"

    def test_trailing_slash_stripped(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para/")
        svc = _make_svc(tmp_path)
        assert svc._para_api_url() == "http://para"


# ─────────────── _cli_path 边界 ──────────────────────────────────


class TestCliPathBoundary:
    """_cli_path 的环境变量和 shutil.which 解析。

    签名: _cli_path(self) -> str
    """

    def test_env_path(self, tmp_path, monkeypatch):
        # 创建真实文件，因为 _cli_path 会检查 Path(value).is_file()
        cli_bin = tmp_path / "codex"
        cli_bin.write_text("#!/bin/sh\n")
        cli_bin.chmod(0o755)
        monkeypatch.setenv("XCMAX_CODEX_CLI_PATH", str(cli_bin))
        svc = _make_svc(tmp_path)
        assert svc._cli_path() == str(cli_bin)

    def test_empty_env_falls_back_to_which(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_PATH", "")
        svc = _make_svc(tmp_path)
        with patch(
            "app.application.super_employee_service.shutil.which", return_value="/found/codex"
        ):
            with patch("app.application.super_employee_service.Path.is_file", return_value=True):
                assert svc._cli_path() == "/found/codex"

    def test_nonexistent_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_PATH", "")
        svc = _make_svc(tmp_path)
        with patch("app.application.super_employee_service.shutil.which", return_value=None):
            with patch("app.application.super_employee_service.Path.is_file", return_value=False):
                assert svc._cli_path() == ""


# ─────────────── _cli_workspace 边界 ─────────────────────────────


class TestCliWorkspaceBoundary:
    """_cli_workspace 的解析逻辑。

    签名: _cli_workspace(self, context: dict) -> str

    产品域（product grant）的安全策略：绝不采信客户提供的宿主路径，
    始终返回隔离临时区（_product_ephemeral_workspace），context/env 无效。
    """

    def test_product_context_workspace_root_is_ignored(self, tmp_path, monkeypatch):
        ws = tmp_path / "ws"
        ws.mkdir()
        svc = _make_svc(tmp_path)
        ctx = {"workspace_root": str(ws)}
        result = Path(svc._cli_workspace(ctx))
        assert result != ws
        assert result.name == "codex_super_employee"
        assert result.parent.name == "xcmax_product_scratch"

    def test_product_env_workspace_is_ignored(self, tmp_path, monkeypatch):
        ws = tmp_path / "envws"
        ws.mkdir()
        monkeypatch.setenv("XCMAX_CODEX_WORKSPACE_ROOT", str(ws))
        svc = _make_svc(tmp_path)
        result = Path(svc._cli_workspace({}))
        assert result != ws
        assert result.name == "codex_super_employee"
        assert result.parent.name == "xcmax_product_scratch"

    def test_default_workspace(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_WORKSPACE_ROOT", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_WORKSPACE_ROOT", raising=False)
        monkeypatch.delenv("MODSTORE_REPO_ROOT", raising=False)
        svc = _make_svc(tmp_path)
        result = svc._cli_workspace({})
        assert isinstance(result, str)


# ─────────────── _cli_idle_timeout / _cli_hard_cap ───────────────


class TestCliTimeoutsBoundary:
    """_cli_idle_timeout_seconds 和 _cli_hard_cap_seconds 的解析。"""

    def test_idle_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", raising=False)
        monkeypatch.delenv("XCMAX_CODEX_CLI_TIMEOUT_SEC", raising=False)
        svc = _make_svc(tmp_path)
        result = svc._cli_idle_timeout_seconds()
        assert isinstance(result, (int, float))
        assert result > 0

    def test_idle_custom(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", "120")
        svc = _make_svc(tmp_path)
        assert svc._cli_idle_timeout_seconds() == 120

    def test_idle_invalid_falls_back(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", "not a number")
        svc = _make_svc(tmp_path)
        result = svc._cli_idle_timeout_seconds()
        assert isinstance(result, (int, float))
        assert result > 0

    def test_hard_cap_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_CLI_HARD_CAP_SEC", raising=False)
        svc = _make_svc(tmp_path)
        result = svc._cli_hard_cap_seconds()
        assert isinstance(result, (int, float))
        assert result > 0

    def test_hard_cap_custom(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_HARD_CAP_SEC", "600")
        svc = _make_svc(tmp_path)
        assert svc._cli_hard_cap_seconds() == 600

    def test_hard_cap_invalid_falls_back(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_HARD_CAP_SEC", "not a number")
        svc = _make_svc(tmp_path)
        result = svc._cli_hard_cap_seconds()
        assert isinstance(result, (int, float))
        assert result > 0


# ─────────────── _dev_loop_enabled ───────────────────────────────


class TestDevLoopEnabledBoundary:
    """_dev_loop_enabled 的环境变量解析。"""

    def test_default_enabled(self, tmp_path, monkeypatch):
        # 默认值为 "1"（启用）
        monkeypatch.delenv("XCMAX_CODEX_DEV_LOOP", raising=False)
        monkeypatch.delenv("XCMAX_CLAUDE_DEV_LOOP", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._dev_loop_enabled() is True

    def test_enabled_explicitly(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "1")
        svc = _make_svc(tmp_path)
        assert svc._dev_loop_enabled() is True

    def test_disabled_explicitly(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "0")
        svc = _make_svc(tmp_path)
        assert svc._dev_loop_enabled() is False

    def test_disabled_variants(self, tmp_path, monkeypatch):
        for val in ("false", "off", "disabled", "0"):
            monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", val)
            svc = _make_svc(tmp_path)
            assert svc._dev_loop_enabled() is False, f"val={val}"

    def test_enabled_variants(self, tmp_path, monkeypatch):
        for val in ("1", "true", "yes", "on"):
            monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", val)
            svc = _make_svc(tmp_path)
            assert svc._dev_loop_enabled() is True, f"val={val}"


# ─────────────── _is_git_repo ────────────────────────────────────


class TestIsGitRepoBoundary:
    """_is_git_repo 的分支覆盖。

    签名: _is_git_repo(self, cwd: str) -> bool
    """

    def test_not_a_repo(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch("app.application.super_employee_service.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                [], 128, stdout="", stderr="not a git repo"
            )
            assert svc._is_git_repo(str(tmp_path)) is False

    def test_exception_returns_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch(
            "app.application.super_employee_service.subprocess.run", side_effect=OSError("boom")
        ):
            assert svc._is_git_repo(str(tmp_path)) is False

    def test_false_stdout(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch("app.application.super_employee_service.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="false", stderr="")
            assert svc._is_git_repo(str(tmp_path)) is False

    def test_true_stdout(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch("app.application.super_employee_service.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="true", stderr="")
            assert svc._is_git_repo(str(tmp_path)) is True

    def test_git_runs_without_interactive_prompts(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
        monkeypatch.delenv("GIT_ASKPASS", raising=False)
        svc = _make_svc(tmp_path)
        with patch("app.application.super_employee_service.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="true", stderr="")
            svc._git(str(tmp_path), "status")
        env = mock_run.call_args.kwargs["env"]
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_ASKPASS"] == "true"


# ─────────────── _clean_cli_stdout ───────────────────────────────


class TestCleanCliStdoutBoundary:
    """_clean_cli_stdout 的过滤逻辑。

    签名: _clean_cli_stdout(self, stdout: str) -> str
    """

    def test_filters_tool_name_lines(self, tmp_path):
        svc = _make_svc(tmp_path)
        stdout = "codex\nreal output\nanother line"
        result = svc._clean_cli_stdout(stdout)
        assert isinstance(result, str)

    def test_filters_empty_lines(self, tmp_path):
        svc = _make_svc(tmp_path)
        stdout = "\n\nreal\n\n"
        result = svc._clean_cli_stdout(stdout)
        assert "real" in result

    def test_empty_input(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._clean_cli_stdout("") == ""

    def test_whitespace_only(self, tmp_path):
        svc = _make_svc(tmp_path)
        result = svc._clean_cli_stdout("   \n   \n")
        assert isinstance(result, str)


# ─────────────── _build_dispatch_request ─────────────────────────


class TestBuildDispatchRequestBoundary:
    """_build_dispatch_request 的字段构造。

    签名: _build_dispatch_request(self, *, request_id, created_at, user_id, message, context) -> dict
    """

    def test_mobile_source_translated(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context={"source": "mobile_chat"},
        )
        assert req["source"] == "xcagi_mobile_im"

    def test_admin_source_preserved(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context={"source": "admin_im"},
        )
        assert req["source"] == "xcagi_admin_im"

    def test_default_source_is_admin(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context={},
        )
        assert req["source"] == "xcagi_admin_im"

    def test_target_devices_list(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context={"target_devices": ["dev1", "dev2"]},
        )
        assert req["target_devices"] == ["dev1", "dev2"]

    def test_default_target_devices(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context={},
        )
        assert req["target_devices"] == ["all"]

    def test_mode_included(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context={"mode": "code"},
        )
        assert req["mode"] == "code"

    def test_default_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context={},
        )
        assert req["mode"] == "code"

    def test_title_truncation(self, tmp_path):
        svc = _make_svc(tmp_path)
        long_msg = "x" * 500
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message=long_msg,
            context={},
        )
        assert len(req["title"]) <= 120

    def test_raw_context_included(self, tmp_path):
        svc = _make_svc(tmp_path)
        ctx = {"custom": "value"}
        req = svc._build_dispatch_request(
            request_id="r1",
            created_at="2025-01-01",
            user_id=1,
            message="任务",
            context=ctx,
        )
        assert req["raw_context"] == ctx
