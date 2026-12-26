from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.application.super_employee.cli import CliExecutionError
from tests.test_application.test_super_employee_service_branch_cov2 import (
    _make_svc,
    _null_runner,
    _stdout_runner,
)

# ───────────────────── _run_dev_task_loop ─────────────────────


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


# ───────────────────── _conversation_mode_enabled ─────────────────────


class TestConversationMode:
    def test_default_enabled(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_CONVERSATION", raising=False)
        monkeypatch.delenv("XCMAX_CLAUDE_CONVERSATION", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._conversation_mode_enabled() is True

    def test_disabled_via_tool_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_CONVERSATION", "0")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._conversation_mode_enabled() is False

    def test_disabled_via_xcmax_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_CONVERSATION", raising=False)
        monkeypatch.setenv("XCMAX_CLAUDE_CONVERSATION", "false")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._conversation_mode_enabled() is False

    def test_disabled_variants(self, tmp_path, monkeypatch) -> None:
        for val in ("off", "disabled", "false"):
            monkeypatch.setenv("XCMAX_CODEX_CONVERSATION", val)
            svc = _make_svc(tmp_path, cli_runner=_null_runner)
            assert svc._conversation_mode_enabled() is False


# ───────────────────── _session_key ─────────────────────


class TestSessionKey:
    def test_with_conversation_id(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._session_key({"conversation_id": "conv1"}) == "codex:conv1"

    def test_without_conversation_id(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._session_key({}) == "codex"

    def test_with_none_context(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._session_key(None) == "codex"  # type: ignore[arg-type]

    def test_with_whitespace_conversation_id(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._session_key({"conversation_id": "  "}) == "codex"


# ───────────────────── _conversation_prompt ─────────────────────


class TestConversationPrompt:
    def test_resuming_returns_text(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        result = svc._conversation_prompt("hello", "/cwd", resuming=True)
        assert result == "hello"

    def test_new_session_includes_instructions(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        result = svc._conversation_prompt("hello", "/cwd", resuming=False)
        assert "超级员工" in result
        assert "hello" in result
        assert "/cwd" in result


# ───────────────────── _conversation_perm ─────────────────────


class TestConversationPerm:
    def test_default_accept_edits(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("DEVFLEET_CLAUDE_PERMISSION_MODE", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._conversation_perm() == "acceptEdits"

    def test_custom_perm(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("DEVFLEET_CLAUDE_PERMISSION_MODE", "bypassPermissions")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._conversation_perm() == "bypassPermissions"

    def test_empty_perm_falls_back(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("DEVFLEET_CLAUDE_PERMISSION_MODE", "")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._conversation_perm() == "acceptEdits"


# ───────────────────── _conversation_cmd ─────────────────────


class TestConversationCmd:
    def test_without_resume(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        cmd = svc._conversation_cmd("/cli", "prompt", None)
        assert "--resume" not in cmd
        assert cmd[-1] == "prompt"

    def test_with_resume(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        cmd = svc._conversation_cmd("/cli", "prompt", "sess-123")
        assert "--resume" in cmd
        assert "sess-123" in cmd


# ───────────────────── _dev_loop_enabled ─────────────────────


class TestDevLoopEnabled:
    def test_default_enabled(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_DEV_LOOP", raising=False)
        monkeypatch.delenv("XCMAX_CLAUDE_DEV_LOOP", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._dev_loop_enabled() is True

    def test_disabled_via_tool_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_DEV_LOOP", "0")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._dev_loop_enabled() is False

    def test_disabled_via_xcmax_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_DEV_LOOP", raising=False)
        monkeypatch.setenv("XCMAX_CLAUDE_DEV_LOOP", "off")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._dev_loop_enabled() is False


# ───────────────────── _is_dispatcher_log ─────────────────────


class TestIsDispatcherLog:
    def test_subtask_prefix(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_log("子任务「abc」已派发") is True

    def test_subtask_not_dispatched_prefix(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_log("子任务未派发") is True

    def test_link_unavailable_prefix(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_log("链路不可用") is True

    def test_device_disconnected_prefix(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_log("设备连接已断开") is True

    def test_manual_prefix(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_log("手动操作") is True

    def test_non_dispatcher_log(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_log("普通日志内容") is False


# ───────────────────── _dedupe_log_tail edge cases ─────────────────────


class TestDedupeLogTailEdge:
    def test_single_item(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._dedupe_log_tail(["only one"]) == "only one"

    def test_all_duplicates(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._dedupe_log_tail(["dup", "dup", "dup"]) == "dup"

    def test_mixed_empty_and_content(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._dedupe_log_tail(["", "real", "", "  "]) == "real"

    def test_custom_max_items(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        logs = [f"item_{i}" for i in range(10)]
        result = svc._dedupe_log_tail(logs, max_items=3)
        assert result.count("\n\n") == 2  # 3 items joined by \n\n

    def test_custom_max_chars(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        logs = ["x" * 100]
        result = svc._dedupe_log_tail(logs, max_chars=50)
        assert len(result) <= 50


# ───────────────────── _is_dispatcher_ack_body ─────────────────────


class TestIsDispatcherAckBody:
    def test_multi_device_marker(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_ack_body("多设备调度器已派发") is True

    def test_queue_marker(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_ack_body("调用队列已满") is True

    def test_channel_marker(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_ack_body("调度通道异常") is True

    def test_no_online_device_marker(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_ack_body("未发现在线可用 Codex 设备") is True

    def test_task_dispatched_marker(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_ack_body("任务已派发到设备") is True

    def test_para_tool_marker(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_ack_body("Para/Codex 已就绪") is True

    def test_no_marker(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._is_dispatcher_ack_body("普通回复") is False


# ───────────────────── _extract_task_id_from_body ─────────────────────


class TestExtractTaskIdFromBody:
    def test_chinese_colon(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._extract_task_id_from_body("任务ID：abc1234567") == "abc1234567"

    def test_english_colon(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._extract_task_id_from_body("任务ID: xyz1234567") == "xyz1234567"

    def test_no_match(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._extract_task_id_from_body("no task id here") == ""

    def test_short_id_ignored(self, tmp_path) -> None:
        # ID must be at least 7 chars total (1 + 6+)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._extract_task_id_from_body("任务ID: abc") == ""


# ───────────────────── _cli_hard_cap_seconds ─────────────────────


class TestCliHardCapSeconds:
    def test_default_3600(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_CLI_HARD_CAP_SEC", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_hard_cap_seconds() == 3600.0

    def test_custom_value(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_CLI_HARD_CAP_SEC", "7200")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_hard_cap_seconds() == 7200.0

    def test_invalid_falls_back(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_CLI_HARD_CAP_SEC", "not a number")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_hard_cap_seconds() == 3600.0


# ───────────────────── _cli_idle_timeout_seconds ─────────────────────


class TestCliIdleTimeoutSeconds:
    def test_default_180(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", raising=False)
        monkeypatch.delenv("XCMAX_CODEX_CLI_TIMEOUT_SEC", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_idle_timeout_seconds() == 180.0

    def test_custom_value(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", "300")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_idle_timeout_seconds() == 300.0

    def test_clamped_to_minimum_15(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", "5")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_idle_timeout_seconds() == 15.0

    def test_invalid_falls_back(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", "bad")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_idle_timeout_seconds() == 180.0

    def test_legacy_timeout_env_var(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_CLI_IDLE_TIMEOUT_SEC", raising=False)
        monkeypatch.setenv("XCMAX_CODEX_CLI_TIMEOUT_SEC", "240")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._cli_idle_timeout_seconds() == 240.0


# ───────────────────── _cli_fix_prompt ─────────────────────


class TestCliFixPrompt:
    def test_includes_verify_msg(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        result = svc._cli_fix_prompt("syntax error on line 5", "/cwd")
        assert "syntax error on line 5" in result
        assert "/cwd" in result

    def test_truncates_long_msg(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        long_msg = "x" * 2000
        result = svc._cli_fix_prompt(long_msg, "/cwd")
        # Message is truncated to 1500 chars in the prompt
        assert "x" * 1500 in result
        assert "x" * 1501 not in result


# ───────────────────── _remove_worktree ─────────────────────


class TestRemoveWorktree:
    def test_calls_git_worktree_remove(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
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

    def test_exception_swallowed(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_git", side_effect=OSError("fail")):
            # Should not raise
            svc._remove_worktree(str(tmp_path), "/wt/path")


# ───────────────────── _is_git_repo ─────────────────────


class TestIsGitRepo:
    def test_true_stdout(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "true\n"
        with patch.object(svc, "_git", return_value=mock_result):
            assert svc._is_git_repo(str(tmp_path)) is True

    def test_false_stdout(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "false\n"
        with patch.object(svc, "_git", return_value=mock_result):
            assert svc._is_git_repo(str(tmp_path)) is False

    def test_nonzero_returncode(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        mock_result = MagicMock()
        mock_result.returncode = 1
        mock_result.stdout = ""
        with patch.object(svc, "_git", return_value=mock_result):
            assert svc._is_git_repo(str(tmp_path)) is False

    def test_exception_returns_false(self, tmp_path) -> None:
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_git", side_effect=OSError("fail")):
            assert svc._is_git_repo(str(tmp_path)) is False


# ───────────────────── _default_http_client ─────────────────────


class TestDefaultHttpClient:
    def test_uses_default_timeout(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_DISPATCH_TIMEOUT_SEC", raising=False)
        monkeypatch.delenv("XCMAX_CODEX_WEBHOOK_TIMEOUT_SEC", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        client = svc._default_http_client()
        assert isinstance(client, httpx.Client)
        client.close()

    def test_uses_dispatch_timeout_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_DISPATCH_TIMEOUT_SEC", "60")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        client = svc._default_http_client()
        assert isinstance(client, httpx.Client)
        client.close()

    def test_uses_webhook_timeout_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_DISPATCH_TIMEOUT_SEC", raising=False)
        monkeypatch.setenv("XCMAX_CODEX_WEBHOOK_TIMEOUT_SEC", "45")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        client = svc._default_http_client()
        assert isinstance(client, httpx.Client)
        client.close()


# ───────────────────── _para_api_url ─────────────────────


class TestParaApiUrl:
    def test_disabled_returns_empty(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == ""

    def test_false_returns_empty(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "false")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == ""

    def test_off_returns_empty(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "off")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == ""

    def test_none_returns_empty(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "none")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == ""

    def test_zero_returns_empty(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "0")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == ""

    def test_trailing_slash_stripped(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test/")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == "http://para.test"

    def test_modstore_env_fallback(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", raising=False)
        monkeypatch.setenv("MODSTORE_PARA_API_URL", "http://modstore.test")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == "http://modstore.test"

    def test_devfleet_env_fallback(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_API_URL", raising=False)
        monkeypatch.setenv("DEVFLEET_API_URL", "http://devfleet.test")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == "http://devfleet.test"

    def test_default_url(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_API_URL", raising=False)
        monkeypatch.delenv("DEVFLEET_API_URL", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._para_api_url() == "http://127.0.0.1:3001"


# ───────────────────── _local_device_id ─────────────────────


class TestLocalDeviceId:
    def test_tool_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "dev-1")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._local_device_id() == "dev-1"

    def test_modstore_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", raising=False)
        monkeypatch.setenv("MODSTORE_PARA_DEVICE_ID", "dev-2")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._local_device_id() == "dev-2"

    def test_devfleet_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_DEVICE_ID", raising=False)
        monkeypatch.setenv("DEVFLEET_DEVICE_ID", "dev-3")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._local_device_id() == "dev-3"

    def test_empty_when_no_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", raising=False)
        monkeypatch.delenv("MODSTORE_PARA_DEVICE_ID", raising=False)
        monkeypatch.delenv("DEVFLEET_DEVICE_ID", raising=False)
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._local_device_id() == ""

    def test_whitespace_stripped(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "  dev-1  ")
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        assert svc._local_device_id() == "dev-1"
