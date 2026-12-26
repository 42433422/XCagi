"""Branch-coverage supplement for super_employee_service.py (round 2).

目标：覆盖 super_employee_service.py 的 101 个缺失分支（当前 73.8% 覆盖率）。

test_super_employee_service_cov.py (147 tests) 和 test_codex_super_employee_service_branch_cov.py
(319 tests) 已覆盖大量基础分支。本文件聚焦仍未覆盖的分支：

- _dispatch：mode=outbox / mode=mcp(para 不可用) / webhook 空 content / webhook 非 JSON
- _dispatch_to_para：httpx.NetworkError / 一般异常(outbox) / 设备 devTool 已匹配
- _para_token：env token / 缓存命中 / 缓存过期 / guest 登录失败 / 无 token
- _para_request：status >= 400 抛异常
- _ensure_para_device：devTool 已匹配 / 无 device_id / updated 非 dict
- _create_para_task：repo_url / task_id 链式 / task 非 dict
- _cli_reply_body：conversation 模式(claude) / dev loop 路径
- _run_conversation_turn：idle/hardcap/resume 失效/新 sid
- _verify_workspace：自定义命令 / py 编译错误 / 无改动 / 重命名路径
- _commit_and_push：无改动 / commit 失败 / push 失败 / 异常
- _run_dev_task_loop：worktree 失败 / 验证失败不重派 / 首轮成功发布
- _prepare_worktree：非 git / worktree add 失败
- _session_get/_session_set：文件读写异常
- _parse_stream_json_full：session_id 提取
- _cli_subprocess_env：代理设置
- _fetch_para_task：各错误分支
- _upsert_result_messages：existing 更新分支
- _refresh_dispatcher_row：无变更 / 有变更
- _cursor_cli_command：trust/force 各组合
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

# ───────────────────── helpers ─────────────────────
from app.application.super_employee.dispatch import _digest
from app.application.super_employee_service import (
    CODEX_PROFILE,
    SuperEmployeeService,
    SuperEmployeeToolProfile,
    _claude_cli_command,
    _cursor_cli_command,
)
from tests.pure_builders import super_employee_request as _make_request


def _make_svc(
    tmp_path: Path,
    *,
    profile: SuperEmployeeToolProfile | None = None,
    cli_runner=None,
    http_client_factory=None,
) -> SuperEmployeeService:
    """构造隔离存储的 SuperEmployeeService。"""
    return SuperEmployeeService(
        profile=profile or CODEX_PROFILE,
        storage_root=tmp_path,
        cli_runner=cli_runner,
        http_client_factory=http_client_factory,
    )


def _null_runner(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _stdout_runner(stdout: str, returncode: int = 0):
    def _run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    return _run


def _mock_response(
    status_code: int = 200,
    json_data: dict | None = None,
    text: str = "",
    content: bytes | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = (
        content if content is not None else (json.dumps(json_data).encode() if json_data else b"")
    )
    resp.text = text or (json.dumps(json_data) if json_data else "")
    resp.json = MagicMock(return_value=json_data or {})
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error", request=MagicMock(), response=resp
        )
    return resp


def _para_ack_response(request, *, task_id="t1", subtask_id="s1", task_status="pending"):
    """Echo the original-request receipt that create_para_task now requires."""
    body = dict((request.kwargs or {}).get("json") or {})
    digest_body = {key: value for key, value in body.items() if key != "client_request_id"}
    return _mock_response(
        status_code=200,
        json_data={
            "task": {"id": task_id, "status": task_status},
            "subtask": {
                "id": subtask_id,
                "task_id": task_id,
                "device_id": body.get("device_id"),
            },
            "request": {
                "client_request_id": body.get("client_request_id"),
                "payload_sha256": _digest(digest_body),
            },
        },
    )


def _recovery_health() -> MagicMock:
    return _mock_response(status_code=200, json_data={"task_request_recovery_version": 1})


def _mock_http_client(
    *,
    post_resp: MagicMock | None = None,
    get_resp: MagicMock | None = None,
    request_resp: MagicMock | None = None,
    post_exc: Exception | None = None,
    get_exc: Exception | None = None,
    request_exc: Exception | None = None,
) -> MagicMock:
    """Build a mock httpx.Client-compatible context manager.

    The returned mock supports ``with client:`` and exposes ``.post`` / ``.get``
    / ``.request`` configured with the provided responses or side effects.
    """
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


# ───────────────────── _cursor_cli_command ─────────────────────


class TestCursorCliCommand:
    def test_trust_enabled_by_default(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("DEVFLEET_CURSOR_TRUST", raising=False)
        monkeypatch.delenv("XCMAX_CURSOR_AGENT_TRUST", raising=False)
        cmd = _cursor_cli_command("/usr/bin/cursor", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "--trust" in cmd
        assert "--force" in cmd

    def test_trust_disabled_via_devfleet_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("DEVFLEET_CURSOR_TRUST", "0")
        monkeypatch.delenv("XCMAX_CURSOR_AGENT_TRUST", raising=False)
        cmd = _cursor_cli_command("/usr/bin/cursor", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "--trust" not in cmd

    def test_trust_disabled_via_xcmax_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("DEVFLEET_CURSOR_TRUST", raising=False)
        monkeypatch.setenv("XCMAX_CURSOR_AGENT_TRUST", "false")
        cmd = _cursor_cli_command("/usr/bin/cursor", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "--trust" not in cmd

    def test_force_disabled(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("DEVFLEET_CURSOR_FORCE", "off")
        cmd = _cursor_cli_command("/usr/bin/cursor", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "--force" not in cmd

    def test_force_disabled_disabled_keyword(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CURSOR_AGENT_FORCE", "disabled")
        cmd = _cursor_cli_command("/usr/bin/cursor", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "--force" not in cmd

    def test_prompt_appended_last(self, tmp_path) -> None:
        cmd = _cursor_cli_command(
            "/usr/bin/cursor", "my prompt", tmp_path / "out.txt", str(tmp_path)
        )
        assert cmd[-1] == "my prompt"


# ───────────────────── _claude_cli_command ─────────────────────


class TestClaudeCliCommand:
    def test_default_permission_mode(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("DEVFLEET_CLAUDE_PERMISSION_MODE", raising=False)
        cmd = _claude_cli_command("/usr/bin/claude", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "acceptEdits" in cmd

    def test_custom_permission_mode(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("DEVFLEET_CLAUDE_PERMISSION_MODE", "bypassPermissions")
        cmd = _claude_cli_command("/usr/bin/claude", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "bypassPermissions" in cmd

    def test_empty_permission_mode_falls_back(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("DEVFLEET_CLAUDE_PERMISSION_MODE", "  ")
        cmd = _claude_cli_command("/usr/bin/claude", "prompt", tmp_path / "out.txt", str(tmp_path))
        assert "acceptEdits" in cmd


# ───────────────────── _dispatch mode branches ─────────────────────


class TestDispatchModeBranches:
    def test_outbox_mode_writes_outbox(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        req = _make_request()
        result = svc._dispatch(req)
        assert result["queued"] is True
        assert result["accepted"] is False
        assert result["reason"] == "dispatch_mode_outbox"

    def test_auto_mode_para_disabled_no_webhook(self, tmp_path, monkeypatch) -> None:
        # When para is disabled and no webhook is configured, the para_reason
        # ("para_dispatcher_disabled") takes precedence over the webhook reason.
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "auto")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_DELEGATE_WEBHOOK", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is False
        assert result["reason"] == "para_dispatcher_disabled"

    def test_para_mode_para_unavailable(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is False
        assert result["reason"] == "para_dispatcher_disabled"

    def test_mcp_mode_para_unavailable(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "mcp")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is False

    def test_unknown_mode_no_webhook(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "unknown_mode")
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_DELEGATE_WEBHOOK", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is False

    def test_webhook_empty_content(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://hook.test")
        mock_resp = _mock_response(status_code=200, json_data=None, content=b"")
        mock_resp.json = MagicMock(side_effect=ValueError("no json"))
        mock_resp.text = ""
        mock_resp.content = b""
        mock_client = _mock_http_client(post_resp=mock_resp)
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is False

    def test_webhook_non_json_body(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://hook.test")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"not json"
        mock_resp.text = "not json"
        mock_resp.json = MagicMock(side_effect=ValueError("bad json"))
        mock_client = _mock_http_client(post_resp=mock_resp)
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is False
        # A successful HTTP exchange without an acknowledgement does not prove
        # that the remote handler made no changes.
        assert result["status"] == "dispatch_unknown"
        assert result["safe_to_fallback"] is False

    def test_webhook_accepted_with_success_flag(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://hook.test")
        mock_resp = _mock_response(status_code=200, json_data={"success": True})
        mock_client = _mock_http_client(post_resp=mock_resp)
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is True
        assert result["status"] == "accepted"

    def test_webhook_accepted_with_accepted_flag(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://hook.test")
        mock_resp = _mock_response(status_code=200, json_data={"accepted": True})
        mock_client = _mock_http_client(post_resp=mock_resp)
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is True

    def test_webhook_exception_preserves_unknown_receipt(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://hook.test")
        mock_client = _mock_http_client(post_exc=ConnectionError("network error"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result = svc._dispatch(req)
        assert result["accepted"] is False
        assert result["status"] == "dispatch_unknown"
        assert result["safe_to_fallback"] is False


# ───────────────────── _dispatch_to_para error branches ─────────────────────


class TestDispatchToParaErrors:
    def test_network_error_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        mock_client = _mock_http_client(get_exc=httpx.NetworkError("net error"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result, reason = svc._dispatch_to_para(req)
        assert result is None
        assert "para_api_unreachable" in reason

    def test_connect_error_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        mock_client = _mock_http_client(get_exc=httpx.ConnectError("connect error"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result, reason = svc._dispatch_to_para(req)
        assert result is None
        assert "para_api_unreachable" in reason

    def test_general_exception_writes_outbox(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
        mock_client = _mock_http_client(get_exc=ValueError("bad value"))
        svc = _make_svc(
            tmp_path,
            cli_runner=_null_runner,
            http_client_factory=lambda: mock_client,
        )
        req = _make_request()
        result, reason = svc._dispatch_to_para(req)
        assert result is not None
        assert result["accepted"] is False
        assert result["status"] == "dispatch_error"


# ───────────────────── _para_token branches ─────────────────────


class TestParaToken:
    def test_env_token_returned_directly(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "env-token-123")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        token = svc._para_token(mock_client, "http://para.test")
        assert token == "env-token-123"
        mock_client.post.assert_not_called()

    def test_modstore_env_token(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.setenv("MODSTORE_PARA_TOKEN", "modstore-token")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        token = svc._para_token(mock_client, "http://para.test")
        assert token == "modstore-token"

    def test_devfleet_env_token(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.setenv("DEVFLEET_TOKEN", "devfleet-token")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        token = svc._para_token(mock_client, "http://para.test")
        assert token == "devfleet-token"

    def test_guest_login_success(self, tmp_path, monkeypatch) -> None:
        from app.application.super_employee_service import _PARA_TOKEN_CACHE

        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        _PARA_TOKEN_CACHE.clear()
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=200, json_data={"token": "guest-token"})
        mock_client.post.return_value = mock_resp
        token = svc._para_token(mock_client, "http://para.test")
        assert token == "guest-token"

    def test_guest_login_access_token_field(self, tmp_path, monkeypatch) -> None:
        from app.application.super_employee_service import _PARA_TOKEN_CACHE

        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        _PARA_TOKEN_CACHE.clear()
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=200, json_data={"access_token": "atoken"})
        mock_client.post.return_value = mock_resp
        token = svc._para_token(mock_client, "http://para.test")
        assert token == "atoken"

    def test_guest_login_failure_clears_cache(self, tmp_path, monkeypatch) -> None:
        from app.application.super_employee_service import _PARA_TOKEN_CACHE

        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        _PARA_TOKEN_CACHE.clear()
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        # Body without "error"/"message" so fallback message is used
        mock_resp = _mock_response(status_code=401, json_data={})
        mock_client.post.return_value = mock_resp
        with pytest.raises(RuntimeError, match="Para guest 登录失败"):
            svc._para_token(mock_client, "http://para.test")
        assert ("http://para.test", "XCMAX_CODEX_SUPER_EMPLOYEE") not in _PARA_TOKEN_CACHE

    def test_guest_login_no_token_raises(self, tmp_path, monkeypatch) -> None:
        from app.application.super_employee_service import _PARA_TOKEN_CACHE

        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        _PARA_TOKEN_CACHE.clear()
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=200, json_data={})
        mock_client.post.return_value = mock_resp
        with pytest.raises(RuntimeError, match="未返回 token"):
            svc._para_token(mock_client, "http://para.test")

    def test_cached_token_returned(self, tmp_path, monkeypatch) -> None:
        import time

        from app.application.super_employee_service import _PARA_TOKEN_CACHE

        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        cache_key = ("http://para.test", "XCMAX_CODEX_SUPER_EMPLOYEE")
        _PARA_TOKEN_CACHE[cache_key] = ("cached-token", time.time() + 600)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        token = svc._para_token(mock_client, "http://para.test")
        assert token == "cached-token"
        mock_client.post.assert_not_called()
        _PARA_TOKEN_CACHE.clear()

    def test_expired_cache_refetches(self, tmp_path, monkeypatch) -> None:
        import time

        from app.application.super_employee_service import _PARA_TOKEN_CACHE

        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        cache_key = ("http://para.test", "XCMAX_CODEX_SUPER_EMPLOYEE")
        _PARA_TOKEN_CACHE[cache_key] = ("expired-token", time.time() - 100)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=200, json_data={"token": "new-token"})
        mock_client.post.return_value = mock_resp
        token = svc._para_token(mock_client, "http://para.test")
        assert token == "new-token"
        _PARA_TOKEN_CACHE.clear()


# ───────────────────── _para_request ─────────────────────


class TestParaRequest:
    def test_status_ge_400_raises(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        # Body without "error"/"message" so fallback message is used
        mock_resp = _mock_response(status_code=403, json_data={})
        mock_client.request.return_value = mock_resp
        with pytest.raises(RuntimeError, match="Para API 请求失败"):
            svc._para_request(mock_client, "http://para.test", "tok", "GET", "/api/devices")

    def test_status_ge_400_returns_body_error(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=403, json_data={"error": "forbidden"})
        mock_client.request.return_value = mock_resp
        with pytest.raises(RuntimeError, match="forbidden"):
            svc._para_request(mock_client, "http://para.test", "tok", "GET", "/api/devices")

    def test_success_returns_body(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=200, json_data={"devices": []})
        mock_client.request.return_value = mock_resp
        body = svc._para_request(mock_client, "http://para.test", "tok", "GET", "/api/devices")
        assert body == {"devices": []}

    def test_post_with_json_body(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=200, json_data={"ok": True})
        mock_client.request.return_value = mock_resp
        body = svc._para_request(
            mock_client,
            "http://para.test",
            "tok",
            "POST",
            "/api/tasks",
            json_body={"title": "t"},
        )
        assert body == {"ok": True}
        # Verify json_body was passed
        call_kwargs = mock_client.request.call_args
        assert call_kwargs.kwargs.get("json") == {"title": "t"}


# ───────────────────── _ensure_para_device ─────────────────────


class TestEnsureParaDevice:
    def test_devtool_already_matches(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        device = {"id": "d1", "devTool": "codex"}
        result = svc._ensure_para_device(MagicMock(), "http://para.test", "tok", device)
        assert result is device

    def test_no_device_id_returns_original(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        device = {"devTool": "other"}
        result = svc._ensure_para_device(MagicMock(), "http://para.test", "tok", device)
        assert result is device

    def test_updated_not_dict_returns_merged(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_resp = _mock_response(status_code=200, json_data={"device": "not a dict"})
        mock_client.request.return_value = mock_resp
        device = {"id": "d1", "devTool": "other"}
        result = svc._ensure_para_device(mock_client, "http://para.test", "tok", device)
        assert result["devTool"] == "codex"
        assert result["id"] == "d1"

    def test_updated_dict_returned(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        updated = {"id": "d1", "devTool": "codex", "name": "updated"}
        mock_resp = _mock_response(status_code=200, json_data={"device": updated})
        mock_client.request.return_value = mock_resp
        device = {"id": "d1", "devTool": "other"}
        result = svc._ensure_para_device(mock_client, "http://para.test", "tok", device)
        assert result == updated


# ───────────────────── _create_para_task ─────────────────────


class TestCreateParaTask:
    def test_repo_url_included(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("MODSTORE_PARA_REPO_URL", "https://repo.git")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_client.get.return_value = _recovery_health()
        mock_client.request.side_effect = lambda *args, **kwargs: _para_ack_response(
            type("Req", (), {"kwargs": kwargs})()
        )
        req = _make_request()
        result = svc._create_para_task(
            mock_client,
            "http://para.test",
            "tok",
            req,
            [{"id": "d1", "name": "dev1"}],
            tier=1,
        )
        assert result["accepted"] is True
        assert result["task_id"] == "t1"
        # Verify repo_url was in the request body
        call_kwargs = mock_client.request.call_args
        assert call_kwargs.kwargs.get("json", {}).get("repo_url") == "https://repo.git"

    def test_missing_task_receipt_is_unknown(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_client.get.return_value = _recovery_health()
        mock_resp = _mock_response(
            status_code=200,
            json_data={"task": "not a dict", "subtask": {"id": "s1"}},
        )
        mock_client.request.return_value = mock_resp
        req = _make_request()
        result = svc._create_para_task(
            mock_client,
            "http://para.test",
            "tok",
            req,
            [{"id": "d1", "name": "dev1"}],
            tier=2,
        )
        assert result["accepted"] is False
        assert result["status"] == "dispatch_unknown"
        assert result["task_id"] == ""

    def test_task_id_chained_across_devices(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_client.get.return_value = _recovery_health()
        # First call returns task with id, second call should include task_id
        subtasks = iter(("s1", "s2"))

        def respond(*args, **kwargs):
            return _para_ack_response(
                type("Req", (), {"kwargs": kwargs})(), task_id="t1", subtask_id=next(subtasks)
            )

        mock_client.request.side_effect = respond
        req = _make_request()
        result = svc._create_para_task(
            mock_client,
            "http://para.test",
            "tok",
            req,
            [{"id": "d1", "name": "dev1"}, {"id": "d2", "name": "dev2"}],
            tier=2,
        )
        assert result["task_id"] == "t1"
        # Second call should have task_id in body
        second_call = mock_client.request.call_args_list[1]
        assert second_call.kwargs.get("json", {}).get("task_id") == "t1"

    def test_subtask_not_dict(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_client = MagicMock()
        mock_client.get.return_value = _recovery_health()
        mock_resp = _mock_response(
            status_code=200,
            json_data={"task": {"id": "t1"}, "subtask": "not a dict"},
        )
        mock_client.request.return_value = mock_resp
        req = _make_request()
        result = svc._create_para_task(
            mock_client,
            "http://para.test",
            "tok",
            req,
            [{"id": "d1", "name": "dev1"}],
            tier=1,
        )
        assert result["accepted"] is False
        assert result["status"] == "dispatch_unknown"
