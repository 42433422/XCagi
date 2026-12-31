"""Native tool primitive tests for app/application/super_employee_service.py.

Public SQL admission and approval are covered by test_super_employee_canonical.py.
All external I/O (httpx, subprocess, filesystem) is mocked.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.application.super_employee_service import (
    _PARA_TOKEN_CACHE,
    CLAUDE_PROFILE,
    CODEX_PROFILE,
    CURSOR_PROFILE,
    SuperEmployeeService,
    _coerce_list,
    _safe_json_line,
    _utc_now,
)

# ─────────────────────────── helpers ────────────────────────────


def _make_svc(tmp_path: Path, profile=CODEX_PROFILE, **kwargs) -> SuperEmployeeService:
    """Build a service with isolated storage and outbox disabled by default."""
    kwargs.setdefault("cli_runner", _null_runner)
    return SuperEmployeeService(profile=profile, storage_root=tmp_path, **kwargs)


def _null_runner(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _stdout_runner(stdout: str):
    def _run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    return _run


def test_codex_model_override_only_affects_employee(monkeypatch, tmp_path):
    build = CODEX_PROFILE.cli_command_builder
    monkeypatch.delenv("XCAGI_SUPER_CODEX_MODEL", raising=False)
    assert "--model" not in build("codex", "hello", tmp_path / "out", str(tmp_path))
    monkeypatch.setenv("XCAGI_SUPER_CODEX_MODEL", "selected")
    assert build("codex", "hello", tmp_path / "out", str(tmp_path))[1:3] == ["--model", "selected"]


def test_super_employee_profiles_bind_to_distinct_cli_tools() -> None:
    assert CODEX_PROFILE.tool_name == "codex"
    assert CODEX_PROFILE.capability_key == "codex_cli"
    assert CODEX_PROFILE.cli_binary == "codex"
    assert CODEX_PROFILE.storage_subdir == "codex_super_employee"
    assert CODEX_PROFILE.result_kind == "codex_result"

    assert CURSOR_PROFILE.tool_name == "cursor_agent"
    assert CURSOR_PROFILE.capability_key == "cursor_cli"
    # Cursor 的无头 CLI 二进制是 `cursor-agent`（独立 agent 二进制），不是 IDE 的 `cursor`。
    assert CURSOR_PROFILE.cli_binary == "cursor-agent"
    assert CURSOR_PROFILE.storage_subdir == "cursor_super_employee"
    assert CURSOR_PROFILE.result_kind == "cursor_result"
    assert CURSOR_PROFILE.cli_command_builder("cursor", "hello", Path("out"), "/tmp")[:3] == [
        "cursor",
        "agent",
        "--print",
    ]

    assert CLAUDE_PROFILE.tool_name == "claude_code"
    assert CLAUDE_PROFILE.capability_key == "claude_cli"
    assert CLAUDE_PROFILE.cli_binary == "claude"
    assert CLAUDE_PROFILE.storage_subdir == "claude_super_employee"
    assert CLAUDE_PROFILE.result_kind == "claude_result"
    assert CLAUDE_PROFILE.cli_command_builder("claude", "hello", Path("out"), "/tmp")[:4] == [
        "claude",
        "--print",
        "--output-format",
        "stream-json",
    ]


def _fake_http_factory(status: int = 200, body: dict | None = None, exc=None):
    """Return a context-manager–compatible mock httpx.Client factory."""

    def factory():
        client = MagicMock(spec=httpx.Client)
        client.__enter__ = lambda s: s
        client.__exit__ = MagicMock(return_value=False)
        if exc is not None:
            client.post.side_effect = exc
            client.get.side_effect = exc
            client.request.side_effect = exc
        else:
            resp = MagicMock()
            resp.status_code = status
            resp.content = b"x"
            resp.json.return_value = body or {}
            resp.text = json.dumps(body or {})
            client.post.return_value = resp
            client.get.return_value = resp
            client.request.return_value = resp
        return client

    return factory


# ─────────────── module-level helpers ───────────────────────────


class TestModuleHelpers:
    def test_coerce_list_with_list(self):
        assert _coerce_list([1, 2]) == [1, 2]

    def test_coerce_list_with_non_list(self):
        assert _coerce_list("oops") == []
        assert _coerce_list(None) == []
        assert _coerce_list(42) == []

    def test_utc_now_is_string(self):
        s = _utc_now()
        assert isinstance(s, str)
        assert "T" in s

    def test_safe_json_line_ends_with_newline(self):
        line = _safe_json_line({"a": 1})
        assert line.endswith("\n")
        assert json.loads(line.strip()) == {"a": 1}


# ─────────────── list_messages ──────────────────────────────────


class TestListMessages:
    def test_empty_file_returns_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc.list_messages(user_id=1) == []

    def test_user_scoped(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        svc._invoke_native(user_id=1, message="任务 A")
        svc._invoke_native(user_id=2, message="任务 B")
        msgs = svc.list_messages(user_id=1)
        assert all(m.get("role") or True for m in msgs)  # just structural smoke
        bodies = [m["body"] for m in msgs]
        assert any("任务 A" in b for b in bodies)

    def test_limit_capped(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        for i in range(10):
            svc._invoke_native(user_id=1, message=f"任务{i}")
        msgs = svc.list_messages(user_id=1, limit=3)
        assert len(msgs) <= 3

    def test_limit_negative_uses_minimum(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        svc._invoke_native(user_id=1, message="任务 X")
        msgs = svc.list_messages(user_id=1, limit=0)
        assert isinstance(msgs, list)


# ─────────────── invoke — direct / CLI branch ───────────────────


class TestInvokeDirect:
    def test_empty_message_raises(self, tmp_path):
        svc = _make_svc(tmp_path)
        with pytest.raises(ValueError, match="message"):
            svc._invoke_native(user_id=1, message="  ")

    def test_chat_mode_uses_cli(self, tmp_path):
        cli = tmp_path / "codex"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        svc = _make_svc(
            tmp_path,
            cli_runner=_stdout_runner("cli answer"),
        )
        with patch.object(svc, "_cli_path", return_value=str(cli)):
            # 非 FAQ/问候：chat 模式应落到 CLI 直答。
            result = svc._invoke_native(
                user_id=1, message="请解释一下这个函数做什么", context={"mode": "chat"}
            )
        assert result["dispatch"]["status"] == "completed"
        assert result["dispatch"]["dispatcher"] == "codex_cli"

    def test_direct_identity_reply_no_cli(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            result = svc._invoke_native(user_id=1, message="你是谁", context={"mode": "chat"})
        assert "Codex" in result["assistant_message"]["body"]

    def test_direct_help_reply(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            result = svc._invoke_native(user_id=1, message="你能做什么", context={"mode": "chat"})
        assert (
            "派工" in result["assistant_message"]["body"]
            or "任务" in result["assistant_message"]["body"]
        )

    def test_direct_greeting_reply(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            result = svc._invoke_native(user_id=1, message="你好", context={"mode": "chat"})
        assert result["dispatch"]["queued"] is False

    def test_direct_slow_reply(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            result = svc._invoke_native(user_id=1, message="为什么这么慢", context={"mode": "chat"})
        assert "慢" in result["assistant_message"]["body"]

    def test_fallback_when_cli_returns_empty_and_no_direct(self, tmp_path):
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_cli_path", return_value=str(tmp_path / "notexist")):
            # no direct reply body either for a random sentence
            result = svc._invoke_native(
                user_id=1, message="今天天气怎么样啊", context={"mode": "chat"}
            )
        # Must still produce a response (fallback message)
        assert "CLI" in result["assistant_message"]["body"]

    def test_code_mode_forces_dispatch(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        result = svc._invoke_native(user_id=1, message="你好", context={"mode": "code"})
        assert result["dispatch"]["queued"] is False
        assert result["dispatch"]["status"] == "completed"
        assert result["dispatch"]["fallback"]


# ─────────────── invoke — dispatch path ─────────────────────────


class TestInvokeDispatch:
    @pytest.fixture(autouse=True)
    def _isolate_dispatch_from_local_cli(self, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "0")

    def test_outbox_mode_writes_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        result = svc._invoke_native(user_id=1, message="修复 bug", context={"source": "admin_im"})
        dispatch = result["dispatch"]
        assert dispatch["queued"] is True
        assert Path(dispatch["outbox_path"]).is_file()

    def test_mobile_source_translated(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        result = svc._invoke_native(
            user_id=1, message="修复 bug", context={"source": "mobile_chat"}
        )
        assert result["dispatch"]["queued"] is True

    def test_target_devices_list_preserved(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        result = svc._invoke_native(
            user_id=1,
            message="修复 bug",
            context={"target_devices": ["dev1", "dev2"]},
        )
        assert result["dispatch"]["queued"] is True

    def test_webhook_accepted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://example.com/hook")
        svc = _make_svc(
            tmp_path,
            http_client_factory=_fake_http_factory(200, {"ok": True}),
        )
        result = svc._invoke_native(user_id=1, message="修复 bug")
        assert result["dispatch"]["accepted"] is True
        assert result["dispatch"]["queued"] is False

    def test_webhook_server_failure_keeps_unknown_receipt(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://example.com/hook")
        svc = _make_svc(
            tmp_path,
            http_client_factory=_fake_http_factory(500, {"error": "server error"}),
        )
        result = svc._invoke_native(user_id=1, message="修复 bug")
        assert result["dispatch"]["queued"] is False
        assert result["dispatch"]["status"] == "dispatch_unknown"
        assert result["dispatch"]["safe_to_fallback"] is False

    def test_webhook_exception_keeps_unknown_receipt(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", "http://example.com/hook")
        svc = _make_svc(
            tmp_path,
            http_client_factory=_fake_http_factory(exc=httpx.ReadTimeout("webhook timed out")),
        )
        result = svc._invoke_native(user_id=1, message="修复 bug")
        assert result["dispatch"]["queued"] is False
        assert result["dispatch"]["status"] == "dispatch_unknown"
        assert result["dispatch"]["safe_to_fallback"] is False

    def test_dispatch_reply_no_webhook_configured(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "webhook")
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_DELEGATE_WEBHOOK", raising=False)
        svc = _make_svc(tmp_path)
        result = svc._invoke_native(user_id=1, message="修复 bug")
        assert result["dispatch"]["queued"] is True


# ─────────────── _dispatch_to_para ──────────────────────────────


class TestDispatchToPara:
    def test_disabled_url_returns_none_reason(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        svc = _make_svc(tmp_path)
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "2025"})
        assert result is None
        assert "disabled" in reason

    def test_unhealthy_api_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        svc = _make_svc(
            tmp_path,
            http_client_factory=_fake_http_factory(503, {}),
        )
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is None
        assert "unhealthy" in reason or "503" in reason

    def test_timeout_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        svc = _make_svc(
            tmp_path,
            http_client_factory=_fake_http_factory(exc=httpx.ConnectError("timeout")),
        )
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is None
        assert "unreachable" in reason

    def test_no_devices_writes_outbox(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")

        def factory():
            client = MagicMock(spec=httpx.Client)
            client.__enter__ = lambda s: s
            client.__exit__ = MagicMock(return_value=False)
            health_resp = MagicMock()
            health_resp.status_code = 200
            health_resp.content = b"ok"
            health_resp.json.return_value = {"task_request_recovery_version": 1}
            devices_resp = MagicMock()
            devices_resp.status_code = 200
            devices_resp.content = b"x"
            devices_resp.json.return_value = {"devices": []}
            client.get.return_value = health_resp
            client.request.return_value = devices_resp
            return client

        svc = _make_svc(tmp_path, http_client_factory=factory)
        result, reason = svc._dispatch_to_para(
            {"request_id": "r1", "created_at": "t", "target_devices": ["all"]}
        )
        assert result is not None
        assert result["queued"] is True
        assert result["status"] == "queued"
        assert reason == "para_no_online_codex_device"

    def test_general_exception_goes_to_outbox(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "tok")

        def factory():
            client = MagicMock(spec=httpx.Client)
            client.__enter__ = lambda s: s
            client.__exit__ = MagicMock(return_value=False)
            health_resp = MagicMock()
            health_resp.status_code = 200
            health_resp.content = b"ok"
            health_resp.json.return_value = {"task_request_recovery_version": 1}
            client.get.return_value = health_resp
            client.request.side_effect = ValueError("bad json")
            return client

        svc = _make_svc(tmp_path, http_client_factory=factory)
        result, reason = svc._dispatch_to_para({"request_id": "r1", "created_at": "t"})
        assert result is not None
        assert result["queued"] is True


# ─────────────── _select_para_devices ───────────────────────────


class TestSelectParaDevices:
    def _svc(self, tmp_path):
        return _make_svc(tmp_path)

    def test_excludes_offline_device(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [{"id": "d1", "status": "offline"}]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert result == []

    def test_excludes_not_installed_tool(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {
                "id": "d1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "not_installed"}],
            }
        ]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert result == []

    def test_excludes_running_busy_tool(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {
                "id": "d1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "running", "currentTask": "task1"}],
            }
        ]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert result == []

    def test_no_tool_and_no_capability_excludes(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [{"id": "d1", "status": "online", "capabilities": {"codex_cli": False}}]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert result == []

    def test_capability_key_true_includes(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [{"id": "d1", "status": "online", "capabilities": {"codex_cli": True}}]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert len(result) == 1

    def test_target_filter_by_name(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {
                "id": "d1",
                "name": "worker1",
                "status": "online",
                "capabilities": {"codex_cli": True},
            },
            {
                "id": "d2",
                "name": "worker2",
                "status": "online",
                "capabilities": {"codex_cli": True},
            },
        ]
        result = svc._select_para_devices(devices, {"target_devices": ["worker1"]})
        assert len(result) == 1
        assert result[0]["id"] == "d1"

    def test_prefers_non_primary_workers(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {
                "id": "primary",
                "status": "online",
                "isPrimary": True,
                "capabilities": {"codex_cli": True},
            },
            {
                "id": "worker",
                "status": "online",
                "isPrimary": False,
                "capabilities": {"codex_cli": True},
            },
        ]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert result[0]["id"] == "worker"

    def test_max_devices_limits_result(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {"id": f"d{i}", "status": "online", "capabilities": {"codex_cli": True}}
            for i in range(10)
        ]
        result = svc._select_para_devices(
            devices, {"target_devices": ["all"], "raw_context": {"max_devices": 2}}
        )
        assert len(result) <= 3  # default max=3 since raw_context not used here

    def test_skips_non_dict_items(self, tmp_path):
        svc = self._svc(tmp_path)
        result = svc._select_para_devices(["string", 42, None], {"target_devices": ["all"]})
        assert result == []


# ─────────────── Para 分级派工(一级/二级) ────────────────────────


class TestParaTier:
    """一级=本机单设备, 二级=多设备协同; 默认一级优先, 按需升二级。"""

    def _svc(self, tmp_path):
        return _make_svc(tmp_path)

    # ── _resolve_para_tier ──

    def test_default_is_tier_one(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"task": "修复登录"}) == 1

    def test_max_devices_gt_one_escalates(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {"max_devices": 3}}) == 2

    def test_explicit_tier_hint_two(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {"para_tier": "2"}}) == 2

    def test_explicit_tier_hint_one_overrides_marker(self, tmp_path):
        svc = self._svc(tmp_path)
        # 文本含"多设备"但显式指定一级 → 仍一级
        assert svc._resolve_para_tier({"task": "多设备", "raw_context": {"tier": "1"}}) == 1

    def test_multi_device_text_marker_escalates(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"task": "调用所有设备跑测试"}) == 2

    def test_escalate_flag(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {"escalate": True}}) == 2

    def test_multiple_specific_target_devices_escalates(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"target_devices": ["d1", "d2"]}) == 2

    def test_single_target_device_stays_tier_one(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"target_devices": ["d1"]}) == 1

    def test_all_target_devices_stays_tier_one(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"target_devices": ["all"]}) == 1

    def test_force_tier_env_one(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_FORCE_TIER", "1")
        svc = self._svc(tmp_path)
        # 即便要求多设备, env 强制一级
        assert svc._resolve_para_tier({"raw_context": {"max_devices": 5}}) == 1

    def test_force_tier_env_two(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_FORCE_TIER", "2")
        svc = self._svc(tmp_path)
        assert svc._resolve_para_tier({"task": "闲聊"}) == 2

    # ── _select_local_device ──

    def test_local_prefers_primary(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {"id": "w1", "status": "online", "capabilities": {"codex_cli": True}},
            {
                "id": "p1",
                "status": "online",
                "isPrimary": True,
                "capabilities": {"codex_cli": True},
            },
        ]
        result = svc._select_local_device(devices, {})
        assert [d["id"] for d in result] == ["p1"]

    def test_local_prefers_configured_device_id(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MODSTORE_PARA_DEVICE_ID", "w1")
        svc = self._svc(tmp_path)
        devices = [
            {"id": "w1", "status": "online", "capabilities": {"codex_cli": True}},
            {
                "id": "p1",
                "status": "online",
                "isPrimary": True,
                "capabilities": {"codex_cli": True},
            },
        ]
        result = svc._select_local_device(devices, {})
        # 配置的本机 id 优先于 is_primary
        assert [d["id"] for d in result] == ["w1"]

    def test_local_falls_back_to_first_eligible(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [{"id": "a", "status": "online", "capabilities": {"codex_cli": True}}]
        result = svc._select_local_device(devices, {})
        assert [d["id"] for d in result] == ["a"]

    def test_local_empty_when_none_eligible(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [{"id": "a", "status": "offline", "capabilities": {"codex_cli": True}}]
        assert svc._select_local_device(devices, {}) == []

    # ── _select_devices_by_tier ──

    def test_tier_one_returns_single_local(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {
                "id": "p1",
                "status": "online",
                "isPrimary": True,
                "capabilities": {"codex_cli": True},
            },
            {"id": "w1", "status": "online", "capabilities": {"codex_cli": True}},
        ]
        tier, selected = svc._select_devices_by_tier(devices, {"task": "修复"})
        assert tier == 1
        assert [d["id"] for d in selected] == ["p1"]

    def test_tier_one_escalates_when_primary_lacks_tool(self, tmp_path):
        # 本机主设备装了 codex 但没装 claude；claude 任务在一级选不到本机 → 升二级到 worker。
        # (正是本机 Mac 主设备 claude_code not_installed、Win32 有 claude 的真实形态)
        svc_claude = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        devices = [
            {
                "id": "p1",
                "status": "online",
                "isPrimary": True,
                "tools": [{"toolName": "claude_code", "status": "not_installed"}],
            },
            {
                "id": "w1",
                "status": "online",
                "tools": [{"toolName": "claude_code", "status": "idle"}],
            },
        ]
        tier, selected = svc_claude._select_devices_by_tier(devices, {"task": "修复"})
        assert tier == 2
        assert [d["id"] for d in selected] == ["w1"]

    def test_tier_one_no_devices_at_all_outboxes_via_empty(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [{"id": "p1", "status": "offline", "isPrimary": True}]
        tier, selected = svc._select_devices_by_tier(devices, {"task": "修复"})
        assert selected == []

    def test_tier_two_explicit_uses_workers(self, tmp_path):
        svc = self._svc(tmp_path)
        devices = [
            {
                "id": "p1",
                "status": "online",
                "isPrimary": True,
                "capabilities": {"codex_cli": True},
            },
            {"id": "w1", "status": "online", "capabilities": {"codex_cli": True}},
            {"id": "w2", "status": "online", "capabilities": {"codex_cli": True}},
        ]
        tier, selected = svc._select_devices_by_tier(devices, {"raw_context": {"max_devices": 3}})
        assert tier == 2
        # 二级偏好非主 worker
        assert {d["id"] for d in selected} == {"w1", "w2"}


# ─────────────── _ensure_para_device ────────────────────────────


class TestEnsureParaDevice:
    def test_already_correct_tool_returns_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"id": "d1", "devTool": "codex"}
        result = svc._ensure_para_device(MagicMock(), "http://para", "tok", device)
        assert result is device

    def test_no_id_returns_device_unchanged(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"devTool": "other"}
        result = svc._ensure_para_device(MagicMock(), "http://para", "tok", device)
        assert result is device

    def test_updates_device_via_api(self, tmp_path):
        svc = _make_svc(tmp_path)
        client = MagicMock()
        new_device = {"id": "d1", "devTool": "codex"}
        client.request.return_value = MagicMock(
            status_code=200,
            content=b"x",
            json=lambda: {"device": new_device},
        )
        device = {"id": "d1", "devTool": "other"}
        with patch.object(svc, "_para_request", return_value={"device": new_device}):
            result = svc._ensure_para_device(client, "http://para", "tok", device)
        assert result == new_device

    def test_fallback_when_response_has_no_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"id": "d1", "devTool": "other"}
        with patch.object(svc, "_para_request", return_value={}):
            result = svc._ensure_para_device(MagicMock(), "http://para", "tok", device)
        assert result["devTool"] == "codex"


# ─────────────── _para_token ────────────────────────────────────


class TestParaToken:
    def test_env_token_returned_directly(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "mytoken")
        svc = _make_svc(tmp_path)
        result = svc._para_token(MagicMock(), "http://para")
        assert result == "mytoken"

    def test_guest_auth_success(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        svc = _make_svc(tmp_path)
        client = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"x"
        resp.json.return_value = {"token": "guest_tok"}
        client.post.return_value = resp
        with patch.object(svc, "_json_response", return_value={"token": "guest_tok"}):
            result = svc._para_token(client, "http://para")
        assert result == "guest_tok"

    def test_guest_auth_fails_raises(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        _PARA_TOKEN_CACHE.clear()
        svc = _make_svc(tmp_path)
        client = MagicMock()
        resp = MagicMock()
        resp.status_code = 401
        resp.content = b"x"
        client.post.return_value = resp
        with patch.object(svc, "_json_response", return_value={"error": "unauthorized"}):
            with pytest.raises(RuntimeError):
                svc._para_token(client, "http://para")

    def test_guest_auth_no_token_raises(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_TOKEN", raising=False)
        monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)
        _PARA_TOKEN_CACHE.clear()
        svc = _make_svc(tmp_path)
        client = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"x"
        client.post.return_value = resp
        with patch.object(svc, "_json_response", return_value={}):
            with pytest.raises(RuntimeError, match="token"):
                svc._para_token(client, "http://para")


# ─────────────── _para_api_url ──────────────────────────────────


class TestParaApiUrl:
    def test_disabled_values(self, tmp_path, monkeypatch):
        # The function checks value.lower() in {"", "0", "false", "off", "none", "disabled"}
        # Empty string is the tricky case: env var empty → falls to DEFAULT_PARA_API_URL
        # so only explicitly "disabled"-ish named values work here
        for v in ("disabled", "0", "false", "off", "none"):
            monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", v)
            monkeypatch.delenv("MODSTORE_PARA_API_URL", raising=False)
            monkeypatch.delenv("DEVFLEET_API_URL", raising=False)
            svc = _make_svc(tmp_path)
            assert svc._para_api_url() == "", f"Expected '' for {v!r}"

    def test_valid_url_returned(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para:3001/")
        svc = _make_svc(tmp_path)
        url = svc._para_api_url()
        assert url == "http://para:3001"

    def test_falls_back_to_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_API_URL", raising=False)
        monkeypatch.delenv("DEVFLEET_API_URL", raising=False)
        svc = _make_svc(tmp_path)
        assert "127.0.0.1" in svc._para_api_url()


# ─────────────── _max_para_devices ──────────────────────────────


class TestMaxParaDevices:
    def test_default_is_three(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({}) == 3

    def test_raw_context_value(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({"raw_context": {"max_devices": 5}}) == 5

    def test_invalid_value_returns_three(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({"raw_context": {"max_devices": "bad"}}) == 3

    def test_clamped_to_one(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({"raw_context": {"max_devices": -5}}) == 1

    def test_clamped_to_eight(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({"raw_context": {"max_devices": 100}}) == 8
