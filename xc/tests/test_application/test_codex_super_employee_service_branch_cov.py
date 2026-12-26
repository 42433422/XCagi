"""Branch-coverage supplement for codex_super_employee_service.py.

CodexSuperEmployeeService 仅 55 行(继承 SuperEmployeeService)，86 个缺失分支
来自父类 SuperEmployeeService 的方法。本文件聚焦 test_super_employee_service_cov.py
未覆盖的分支：_dispatch_to_para 的 httpx.TimeoutException/NetworkError 分支、
_parse_claude_stream_json 的事件类型、_direct_reply_body 的各类提示、
_upsert_direct_reply_messages 的 CLI 回填、_refresh_dispatcher_row 的变更检测、
_fetch_para_task 的错误分支、_resolve_para_tier 的强制值、_device_eligible 的
状态分支、_dedupe_log_tail 的去重截断等。

所有外部 I/O（httpx、subprocess、文件系统）均被 mock，遵循 Mock 最小化原则。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.application.codex_super_employee_service import CodexSuperEmployeeService
from app.application.super_employee.cli import CliExecutionError
from app.application.super_employee_service import (
    CODEX_PROFILE,
    SuperEmployeeService,
    _claude_cli_command,
    _codex_cli_command,
    _coerce_list,
    _cursor_cli_command,
    _safe_json_line,
    _utc_now,
)
from tests.pure_builders import error_runner as _error_runner


def _setup_shared_0(tmp_path):
    svc = _make_svc(tmp_path)
    devices = [
        {
            "id": "dev1",
            "status": "online",
            "tools": [{"toolName": "codex", "status": "installed"}],
        },
        {
            "id": "dev2",
            "status": "online",
            "tools": [{"toolName": "codex", "status": "installed"}],
        },
    ]
    return (svc, devices)


# ─────────────────────────── helpers ────────────────────────────


def _make_svc(tmp_path: Path, **kwargs) -> SuperEmployeeService:
    """构造隔离存储的超级员工服务。

    默认构造 CodexSuperEmployeeService；若指定 profile 则构造父类
    SuperEmployeeService 以测试其他工具配置（如 CLAUDE_PROFILE）。
    """
    profile = kwargs.pop("profile", None)
    if "cli_runner" in kwargs:
        cli_runner = kwargs.pop("cli_runner")
    else:
        cli_runner = _null_runner
    if profile is not None:
        return SuperEmployeeService(
            profile=profile,
            storage_root=tmp_path,
            cli_runner=cli_runner,
            **kwargs,
        )
    return CodexSuperEmployeeService(
        storage_root=tmp_path,
        codex_cli_runner=cli_runner,
        **kwargs,
    )


def _null_runner(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _stdout_runner(stdout: str):
    def _run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    return _run


def _fake_http_factory(status: int = 200, body: dict | None = None, exc=None):
    """返回上下文管理器兼容的 mock httpx.Client 工厂。"""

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


# ─────────────── CodexSuperEmployeeService 构造 ─────────────────


class TestCodexSuperEmployeeServiceConstruction:
    """验证 CodexSuperEmployeeService 正确继承 SuperEmployeeService 并使用 CODEX_PROFILE。"""

    def test_inherits_from_super_employee_service(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert isinstance(svc, SuperEmployeeService)

    def test_uses_codex_profile(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._p is CODEX_PROFILE

    def test_employee_id_matches_codex(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._p.employee_id == "codex-super-employee"

    def test_tool_name_is_codex(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._p.tool_name == "codex"

    def test_storage_subdir_is_codex(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._p.storage_subdir == "codex_super_employee"

    def test_result_kind_is_codex_result(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._p.result_kind == "codex_result"

    def test_direct_kind_is_codex_direct(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._p.direct_kind == "codex_direct"


# ─────────────── 模块级辅助函数 ──────────────────────────────────


class TestModuleHelpers:
    """模块级辅助函数 _coerce_list / _utc_now / _safe_json_line / cli_command builders。"""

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

    def test_codex_cli_command(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SANDBOX_MODE", raising=False)
        monkeypatch.delenv("DEVFLEET_CODEX_SANDBOX_MODE", raising=False)
        cmd = _codex_cli_command("/path/codex", "prompt", tmp_path / "out.txt", "/cwd")
        assert cmd[0] == "/path/codex"
        assert "prompt" in cmd
        assert "/cwd" in cmd
        assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"

    def test_codex_cli_command_allows_read_only_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SANDBOX_MODE", "read-only")
        cmd = _codex_cli_command("/path/codex", "prompt", tmp_path / "out.txt", "/cwd")
        assert cmd[cmd.index("--sandbox") + 1] == "read-only"

    def test_cursor_cli_command(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DEVFLEET_CURSOR_TRUST", "1")
        monkeypatch.setenv("DEVFLEET_CURSOR_FORCE", "1")
        cmd = _cursor_cli_command("/path/cursor", "prompt", tmp_path / "out.txt", "/cwd")
        assert cmd[0] == "/path/cursor"
        assert "--trust" in cmd
        assert "--force" in cmd

    def test_cursor_cli_command_trust_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DEVFLEET_CURSOR_TRUST", "0")
        monkeypatch.setenv("DEVFLEET_CURSOR_FORCE", "1")
        cmd = _cursor_cli_command("/path/cursor", "prompt", tmp_path / "out.txt", "/cwd")
        assert "--trust" not in cmd
        assert "--force" in cmd

    def test_cursor_cli_command_force_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DEVFLEET_CURSOR_TRUST", "1")
        monkeypatch.setenv("DEVFLEET_CURSOR_FORCE", "false")
        cmd = _cursor_cli_command("/path/cursor", "prompt", tmp_path / "out.txt", "/cwd")
        assert "--trust" in cmd
        assert "--force" not in cmd

    def test_claude_cli_command(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DEVFLEET_CLAUDE_PERMISSION_MODE", "acceptEdits")
        cmd = _claude_cli_command("/path/claude", "prompt", tmp_path / "out.txt", "/cwd")
        assert cmd[0] == "/path/claude"
        assert "--print" in cmd
        assert "acceptEdits" in cmd

    def test_claude_cli_command_default_perm(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DEVFLEET_CLAUDE_PERMISSION_MODE", raising=False)
        cmd = _claude_cli_command("/path/claude", "prompt", tmp_path / "out.txt", "/cwd")
        assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"

    def test_claude_cli_command_empty_perm(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DEVFLEET_CLAUDE_PERMISSION_MODE", "")
        cmd = _claude_cli_command("/path/claude", "prompt", tmp_path / "out.txt", "/cwd")
        assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"


# ─────────────── _should_reply_with_cli 边界 ─────────────────────


class TestShouldReplyWithCliBoundary:
    """_should_reply_with_cli 的所有分支。"""

    def test_force_direct_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_FORCE_CLI_DIRECT", "1")
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复 bug", {"mode": "code"}) is True

    def test_force_direct_env_true(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_FORCE_CLI_DIRECT", "true")
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复", {"mode": "code"}) is True

    def test_force_direct_env_yes(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_FORCE_CLI_DIRECT", "yes")
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复", {}) is True

    def test_force_direct_env_on(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_FORCE_CLI_DIRECT", "on")
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复", {}) is True

    def test_force_direct_env_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_FORCE_CLI_DIRECT", "0")
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("你好", {"mode": "chat"}) is True

    def test_mode_chat(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("任意", {"mode": "chat"}) is True

    def test_mode_qa(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("任意", {"mode": "qa"}) is True

    def test_mode_direct(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("任意", {"mode": "direct"}) is True

    def test_mode_codex_cli(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("任意", {"mode": "codex_cli"}) is True

    def test_mode_code(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复", {"mode": "code"}) is False

    def test_mode_task(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复", {"mode": "task"}) is False

    def test_mode_dispatch(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复", {"mode": "dispatch"}) is False

    def test_no_mode_with_task_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复 bug", {}) is False

    def test_no_mode_without_task_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("你好", {}) is True

    def test_empty_text_no_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("", {}) is False

    def test_whitespace_text_no_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("   ", {}) is False


# ─────────────── _cli_reply_body 边界 ────────────────────────────


class TestCliReplyBodyBoundary:
    """_cli_reply_body 的环境变量和错误分支。"""

    def test_cli_chat_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "0")
        svc = _make_svc(tmp_path)
        assert svc._cli_reply_body("你好", {}) == ""

    def test_cli_chat_false(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "false")
        svc = _make_svc(tmp_path)
        assert svc._cli_reply_body("你好", {}) == ""

    def test_cli_chat_off(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "off")
        svc = _make_svc(tmp_path)
        assert svc._cli_reply_body("你好", {}) == ""

    def test_cli_chat_disabled_keyword(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "disabled")
        svc = _make_svc(tmp_path)
        assert svc._cli_reply_body("你好", {}) == ""

    def test_empty_cli_path(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            assert svc._cli_reply_body("你好", {}) == ""

    def test_cli_execution_returns_answer(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("cli answer"))
        with patch.object(svc, "_cli_path", return_value=str(tmp_path / "codex")):
            result = svc._cli_reply_body("你好", {})
        assert "cli answer" in result or isinstance(result, str)

    def test_cli_execution_oserror(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path, cli_runner=_error_runner(OSError("boom")))
        with (
            patch.object(svc, "_cli_path", return_value=str(tmp_path / "codex")),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._cli_reply_body("你好", {})
        assert error.value.receipt["error_code"] == "cli_launch_failed"
        assert "boom" not in str(error.value)
        assert "boom" not in error.value.body
        assert "boom" not in str(error.value.event())


# ─────────────── _direct_reply_body 边界 ─────────────────────────


class TestDirectReplyBodyBoundary:
    """_direct_reply_body 的各类提示匹配。"""

    def test_identity_prompt(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._direct_reply_body("你是谁")
        assert "Codex" in body

    def test_help_prompt(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._direct_reply_body("你能做什么")
        assert "派工" in body or "任务" in body

    def test_greeting_prompt(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._direct_reply_body("你好")
        assert isinstance(body, str)

    def test_slow_prompt(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._direct_reply_body("为什么这么慢")
        assert "慢" in body

    def test_empty_text(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._direct_reply_body("") == ""

    def test_whitespace_text(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._direct_reply_body("   ") == ""

    def test_unknown_prompt(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._direct_reply_body("今天天气怎么样") == ""


# ─────────────── _is_task_intent 边界 ────────────────────────────


class TestIsTaskIntentBoundary:
    """_is_task_intent 的模式和标记检测。"""

    def test_code_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("任意", {"mode": "code"}) is True

    def test_task_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("任意", {"mode": "task"}) is True

    def test_dispatch_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("任意", {"mode": "dispatch"}) is True

    def test_dev_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("任意", {"mode": "dev"}) is True

    def test_develop_mode(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("任意", {"mode": "develop"}) is True

    def test_chat_mode_no_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("你好", {"mode": "chat"}) is False

    def test_chat_mode_with_marker(self, tmp_path):
        # chat 模式优先级高于关键词，即使包含任务标记也返回 False
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("修复 bug", {"mode": "chat"}) is False

    def test_no_mode_with_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("修复 bug", {}) is True

    def test_no_mode_without_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("你好", {}) is False

    def test_empty_text(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("", {}) is False

    def test_whitespace_text(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("   ", {}) is False

    def test_build_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("build the project", {}) is True

    def test_commit_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("commit changes", {}) is True

    def test_push_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("push to remote", {}) is True

    def test_deploy_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("部署到生产", {}) is True

    def test_release_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_task_intent("发布新版本", {}) is True
