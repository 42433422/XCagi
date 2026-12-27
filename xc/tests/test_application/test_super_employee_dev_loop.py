from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.application.super_employee.cli import CliExecutionError
from tests.test_application.test_super_employee_service_branch_cov2 import (
    _make_svc,
    _null_runner,
    _stdout_runner,
)


class TestRunDevTaskLoop:
    def test_worktree_fail_falls_back_to_cli_once(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("cli answer"))
        with (
            patch.object(svc, "_prepare_worktree", return_value=None),
            patch.object(svc, "_is_git_repo", return_value=False),
            patch("app.application.super_employee.development.Path.exists", return_value=False),
        ):
            result = svc._run_dev_task_loop("/fake/cli", "do task", str(tmp_path))
            assert "cli answer" in result

    def test_selected_branch_worktree_fail_does_not_write_live_checkout(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("cli answer"))
        with (
            patch.object(svc, "_prepare_worktree", return_value=None),
            patch.object(svc, "_run_cli_once") as run_once,
            pytest.raises(CliExecutionError) as error,
        ):
            svc._run_dev_task_loop(
                "/fake/cli",
                "do task",
                str(tmp_path),
                {"branch_context": "feature/mobile"},
            )
        assert error.value.receipt["error_code"] == "development_workspace_unavailable"
        assert error.value.receipt["execution_state"] == "not_started"
        run_once.assert_not_called()

    @pytest.mark.parametrize("legacy_fix_limit", ["1", "4", "invalid"])
    def test_verify_failure_preserves_original_without_retry(
        self, tmp_path, monkeypatch, legacy_fix_limit
    ) -> None:
        monkeypatch.setenv("XCMAX_DEV_LOOP_MAX_FIX", legacy_fix_limit)
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("original output"))
        wt_path = str(tmp_path / "wt")
        Path(wt_path).mkdir()
        with (
            patch.object(svc, "_prepare_worktree", return_value=(wt_path, "branch")),
            patch.object(svc, "_run_cli_once", return_value="original output") as run_once,
            patch.object(
                svc, "_verify_workspace", side_effect=[(False, "error"), (True, "ok")]
            ) as verify,
            patch.object(svc, "_commit_and_push", return_value=(True, "pushed")) as publish,
            patch.object(svc, "_remove_worktree") as cleanup,
            pytest.raises(CliExecutionError) as error,
        ):
            svc._run_dev_task_loop("/fake/cli", "do task", str(tmp_path))
        assert error.value.receipt["error_code"] == "development_verification_failed"
        assert error.value.receipt["partial_text"] == "original output"
        assert error.value.receipt["workspace"] == wt_path
        assert error.value.receipt["workspace_preserved"] is True
        assert error.value.receipt["outcome"] == "unknown"
        assert error.value.receipt["retryable"] is False
        run_once.assert_called_once()
        verify.assert_called_once_with(wt_path)
        publish.assert_not_called()
        cleanup.assert_not_called()

    def test_success_path(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("done"))
        wt_path = str(tmp_path / "wt")
        Path(wt_path).mkdir()
        with (
            patch.object(svc, "_prepare_worktree", return_value=(wt_path, "branch")),
            patch.object(svc, "_run_cli_once", return_value="done") as run_once,
            patch.object(svc, "_verify_workspace", return_value=(True, "ok")) as verify,
            patch.object(svc, "_commit_and_push", return_value=(True, "pushed")) as publish,
            patch.object(svc, "_remove_worktree") as cleanup,
        ):
            result = svc._run_dev_task_loop("/fake/cli", "do task", str(tmp_path))
            assert "done" in result
            assert "✅" in result
        run_once.assert_called_once()
        verify.assert_called_once_with(wt_path)
        publish.assert_called_once_with(wt_path, "branch", "do task")
        cleanup.assert_called_once_with(str(tmp_path), wt_path)


@pytest.fixture
def svc(tmp_path):
    return _make_svc(tmp_path, cli_runner=_null_runner)


@pytest.mark.parametrize("flag", ["0", "off", "disabled", "false"])
def test_conversation_disabled_via_tool_env(svc, monkeypatch, flag):
    monkeypatch.setenv("XCMAX_CODEX_CONVERSATION", flag)
    assert svc._conversation_mode_enabled() is False


@pytest.mark.parametrize("legacy", [None, "false"])
def test_conversation_default_or_legacy_env(svc, monkeypatch, legacy):
    _env(monkeypatch, "XCMAX_CODEX_CONVERSATION", None)
    _env(monkeypatch, "XCMAX_CLAUDE_CONVERSATION", legacy)
    assert svc._conversation_mode_enabled() is (legacy is None)


@pytest.mark.parametrize(
    "context,expected",
    [
        ({"conversation_id": "conv1"}, "codex:conv1"),
        ({}, "codex"),
        (None, "codex"),
        ({"conversation_id": "  "}, "codex"),
    ],
)
def test_session_key(svc, context, expected):
    assert svc._session_key(context) == expected


def test_resuming_returns_text(svc):
    assert svc._conversation_prompt("hello", "/cwd", resuming=True) == "hello"


def test_new_session_includes_instructions(svc):
    result = svc._conversation_prompt("hello", "/cwd", resuming=False)
    assert "超级员工" in result
    assert "hello" in result
    assert "/cwd" in result


def _env(monkeypatch, key, value):
    if value is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize(
    "setting,expected",
    [(None, "acceptEdits"), ("bypassPermissions", "bypassPermissions"), ("", "acceptEdits")],
)
def test_conversation_perm(svc, monkeypatch, setting, expected):
    _env(monkeypatch, "DEVFLEET_CLAUDE_PERMISSION_MODE", setting)
    assert svc._conversation_perm() == expected


def test_conversation_cmd_without_resume(svc):
    cmd = svc._conversation_cmd("/cli", "prompt", None)
    assert "--resume" not in cmd
    assert cmd[-1] == "prompt"


def test_conversation_cmd_with_resume(svc):
    cmd = svc._conversation_cmd("/cli", "prompt", "sess-123")
    assert "--resume" in cmd
    assert "sess-123" in cmd


@pytest.mark.parametrize(
    "tool,legacy,expected", [(None, None, True), ("0", None, False), (None, "off", False)]
)
def test_dev_loop_enabled(svc, monkeypatch, tool, legacy, expected):
    _env(monkeypatch, "XCMAX_CODEX_DEV_LOOP", tool)
    if not tool:
        _env(monkeypatch, "XCMAX_CLAUDE_DEV_LOOP", legacy)
    assert svc._dev_loop_enabled() is expected


@pytest.mark.parametrize(
    "line,expected",
    [
        ("子任务「abc」已派发", True),
        ("子任务未派发", True),
        ("链路不可用", True),
        ("设备连接已断开", True),
        ("手动操作", True),
        ("普通日志内容", False),
    ],
)
def test_is_dispatcher_log(svc, line, expected):
    assert svc._is_dispatcher_log(line) is expected


@pytest.mark.parametrize(
    "logs,expected",
    [
        (["only one"], "only one"),
        (["dup", "dup", "dup"], "dup"),
        (["", "real", "", "  "], "real"),
    ],
)
def test_dedupe_log_tail(svc, logs, expected):
    assert svc._dedupe_log_tail(logs) == expected


def test_custom_max_items(svc):
    logs = [f"item_{i}" for i in range(10)]
    result = svc._dedupe_log_tail(logs, max_items=3)
    assert result.count("\n\n") == 2


def test_custom_max_chars(svc):
    result = svc._dedupe_log_tail(["x" * 100], max_chars=50)
    assert len(result) <= 50


@pytest.mark.parametrize(
    "message,expected",
    [
        ("多设备调度器已派发", True),
        ("调用队列已满", True),
        ("调度通道异常", True),
        ("未发现在线可用 Codex 设备", True),
        ("任务已派发到设备", True),
        ("Para/Codex 已就绪", True),
        ("普通回复", False),
    ],
)
def test_dispatcher_ack_body(svc, message, expected):
    assert svc._is_dispatcher_ack_body(message) is expected


@pytest.mark.parametrize(
    "message,expected",
    [
        ("任务ID：abc1234567", "abc1234567"),
        ("任务ID: xyz1234567", "xyz1234567"),
        ("no task id here", ""),
        ("任务ID: abc", ""),
    ],
)
def test_extract_task_id_from_body(svc, message, expected):
    assert svc._extract_task_id_from_body(message) == expected


@pytest.mark.parametrize(
    "setting,expected", [(None, 3600.0), ("7200", 7200.0), ("not a number", 3600.0)]
)
def test_cli_hard_cap_seconds(svc, monkeypatch, setting, expected):
    _env(monkeypatch, "XCMAX_CODEX_CLI_HARD_CAP_SEC", setting)
    assert svc._cli_hard_cap_seconds() == expected


@pytest.mark.parametrize(
    "setting,legacy,expected",
    [
        (None, None, 180.0),
        ("300", None, 300.0),
        ("5", None, 15.0),
        ("bad", None, 180.0),
        (None, "240", 240.0),
    ],
)
def test_cli_idle_timeout_seconds(svc, monkeypatch, setting, legacy, expected):
    _env(monkeypatch, "XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", setting)
    if setting is None:
        _env(monkeypatch, "XCMAX_CODEX_CLI_TIMEOUT_SEC", legacy)
    assert svc._cli_idle_timeout_seconds() == expected


def test_cli_fix_prompt_includes_verify_msg(svc):
    result = svc._cli_fix_prompt("syntax error on line 5", "/cwd")
    assert "syntax error on line 5" in result
    assert "/cwd" in result


def test_cli_fix_prompt_truncates_long_msg(svc):
    result = svc._cli_fix_prompt("x" * 2000, "/cwd")
    assert "x" * 1500 in result
    assert "x" * 1501 not in result


class TestRemoveWorktree:
    def test_calls_git_worktree_remove(self, svc, tmp_path) -> None:
        with patch.object(svc, "_git") as mock_git:
            mock_git.side_effect = [
                subprocess.CompletedProcess([], 0, "", ""),
                subprocess.CompletedProcess([], 0, "refs/remotes/origin/fixture", ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
            assert svc._remove_worktree(str(tmp_path), "/wt/path") == "removed"
            assert mock_git.call_args.args == (
                str(tmp_path), "-c", "status.showUntrackedFiles=all", "worktree", "remove",
                "--", "/wt/path",
            )

    def test_exception_swallowed(self, svc, tmp_path) -> None:
        with patch.object(svc, "_git", side_effect=OSError("fail")):
            # Should not raise
            svc._remove_worktree(str(tmp_path), "/wt/path")


@pytest.mark.parametrize(
    "code,stdout,expected", [(0, "true\n", True), (0, "false\n", False), (1, "", False)]
)
def test_is_git_repo(svc, tmp_path, code, stdout, expected):
    with patch.object(svc, "_git", return_value=subprocess.CompletedProcess([], code, stdout)):
        assert svc._is_git_repo(str(tmp_path)) is expected


def test_git_exception_returns_false(svc, tmp_path):
    with patch.object(svc, "_git", side_effect=OSError("fail")):
        assert svc._is_git_repo(str(tmp_path)) is False


@pytest.mark.parametrize("dispatch,webhook", [(None, None), ("60", None), (None, "45")])
def test_default_http_client(svc, monkeypatch, dispatch, webhook):
    _env(monkeypatch, "XCMAX_CODEX_DISPATCH_TIMEOUT_SEC", dispatch)
    if dispatch is None:
        _env(monkeypatch, "XCMAX_CODEX_WEBHOOK_TIMEOUT_SEC", webhook)
    with svc._default_http_client() as client:
        assert isinstance(client, httpx.Client)


@pytest.mark.parametrize(
    "tool,store,fleet,expected",
    [
        ("disabled", None, None, ""),
        ("false", None, None, ""),
        ("off", None, None, ""),
        ("none", None, None, ""),
        ("0", None, None, ""),
        ("http://para.test/", None, None, "http://para.test"),
        (None, "http://modstore.test", None, "http://modstore.test"),
        (None, None, "http://devfleet.test", "http://devfleet.test"),
        (None, None, None, "http://127.0.0.1:3001"),
    ],
)
def test_para_api_url(svc, monkeypatch, tool, store, fleet, expected):
    _env(monkeypatch, "XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", tool)
    if tool is None:
        _env(monkeypatch, "MODSTORE_PARA_API_URL", store)
        if store is None:
            _env(monkeypatch, "DEVFLEET_API_URL", fleet)
    assert svc._para_api_url() == expected


@pytest.mark.parametrize(
    "tool,store,fleet,expected",
    [
        ("dev-1", None, None, "dev-1"),
        (None, "dev-2", None, "dev-2"),
        (None, None, "dev-3", "dev-3"),
        (None, None, None, ""),
        ("  dev-1  ", None, None, "dev-1"),
    ],
)
def test_local_device_id(svc, monkeypatch, tool, store, fleet, expected):
    _env(monkeypatch, "XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", tool)
    if tool is None:
        _env(monkeypatch, "MODSTORE_PARA_DEVICE_ID", store)
        if store is None:
            _env(monkeypatch, "DEVFLEET_DEVICE_ID", fleet)
    assert svc._local_device_id() == expected
