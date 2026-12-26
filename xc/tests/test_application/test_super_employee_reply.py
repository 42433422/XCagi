from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.application.super_employee.cli import CliExecutionError
from app.application.super_employee_service import (
    CLAUDE_PROFILE,
    CODEX_PROFILE,
    DISPATCHER_MESSAGE_KIND,
)
from tests.pure_builders import error_runner as _error_runner
from tests.test_application.test_super_employee_service_cov import (
    _make_svc,
    _stdout_runner,
)

# ─────────────── _cli_reply_body ────────────────────────────────


class TestCliReplyBody:
    def test_cli_disabled_env_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "0")
        svc = _make_svc(tmp_path)
        assert svc._cli_reply_body("hi", {}) == ""

    def test_no_cli_path_returns_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            assert svc._cli_reply_body("hi", {}) == ""

    def test_timeout_raises_explicit_failure(self, tmp_path):
        cli = tmp_path / "codex"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        svc = _make_svc(tmp_path, cli_runner=_error_runner(subprocess.TimeoutExpired("cmd", 45)))
        with (
            patch.object(svc, "_cli_path", return_value=str(cli)),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._cli_reply_body("hi", {})
        assert error.value.receipt["error_code"] == "cli_timeout"
        assert error.value.payload()["reconciliation_required"] is True
        assert error.value.receipt["reconciliation_required"] is True

    def test_os_error_raises_explicit_failure(self, tmp_path):
        cli = tmp_path / "codex"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        svc = _make_svc(tmp_path, cli_runner=_error_runner(OSError("no such")))
        with (
            patch.object(svc, "_cli_path", return_value=str(cli)),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._cli_reply_body("hi", {})
        assert error.value.receipt["error_code"] == "cli_launch_failed"
        assert "no such" not in str(error.value)
        assert "no such" not in error.value.body
        assert "no such" not in str(error.value.event())

    def test_reads_output_file_when_exists(self, tmp_path):
        cli = tmp_path / "codex"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)

        def runner_with_file(cmd, **kw):
            # Write to the --output-last-message path
            idx = cmd.index("--output-last-message")
            Path(cmd[idx + 1]).write_text("file output", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        svc = _make_svc(tmp_path, cli_runner=runner_with_file)
        with patch.object(svc, "_cli_path", return_value=str(cli)):
            result = svc._cli_reply_body("hi", {})
        assert result == "file output"

    def test_falls_back_to_stdout(self, tmp_path):
        cli = tmp_path / "codex"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("stdout answer"))
        with patch.object(svc, "_cli_path", return_value=str(cli)):
            # cli_reads_output_file=True but file not created → falls through to stdout
            result = svc._cli_reply_body("hi", {})
        assert "stdout answer" in result

    def test_returncode_nonzero_raises_explicit_failure(self, tmp_path):
        cli = tmp_path / "codex"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)

        def fail_runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="something bad")

        svc = _make_svc(tmp_path, cli_runner=fail_runner)
        with (
            patch.object(svc, "_cli_path", return_value=str(cli)),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._cli_reply_body("hi", {})
        assert error.value.receipt["error_code"] == "cli_nonzero_exit"
        assert error.value.receipt["exit_code"] == 1
        assert "something bad" not in str(error.value)
        assert "something bad" not in error.value.body
        assert "something bad" not in str(error.value.event())

    def test_claude_profile_reads_stdout(self, tmp_path):
        import json as _json

        cli = tmp_path / "claude"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        # CLAUDE_PROFILE uses cli_stream_json=True, so output must be stream-json events.
        stream_line = _json.dumps({"type": "result", "result": "claude answer"})
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE, cli_runner=_stdout_runner(stream_line))
        with patch.object(svc, "_cli_path", return_value=str(cli)):
            result = svc._cli_reply_body("hi", {})
        assert "claude answer" in result


# ─────────────── _clean_cli_stdout ──────────────────────────────


class TestCleanCliStdout:
    def test_filters_tool_name_line(self, tmp_path):
        svc = _make_svc(tmp_path)
        out = svc._clean_cli_stdout("codex\nsome real output\ntokens used\n123,456")
        assert "codex" not in out.splitlines()
        assert "tokens used" not in out
        assert "some real output" in out

    def test_filters_numeric_lines(self, tmp_path):
        svc = _make_svc(tmp_path)
        out = svc._clean_cli_stdout("1,234\nreal\n56789")
        assert "1,234" not in out
        assert "real" in out

    def test_empty_lines_stripped(self, tmp_path):
        svc = _make_svc(tmp_path)
        out = svc._clean_cli_stdout("\n\nresult\n\n")
        assert out == "result"


# ─────────────── _dispatch_reply ────────────────────────────────


class TestDispatchReply:
    # _dispatch_reply 已统一返回"思考中..."避免向用户暴露派工实现细节。
    # 以下测试验证该方法对各种 dispatch 状态均返回约定占位语。

    def test_para_accepted(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {
            "accepted": True,
            "dispatcher": "para_api",
            "task_id": "task123",
            "devices": [{"id": "d1"}],
        }
        assert svc._dispatch_reply(dispatch) == "思考中..."

    def test_para_accepted_no_task_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {
            "accepted": True,
            "dispatcher": "para_api",
            "task_id": "",
            "devices": [{"id": "d1"}, {"id": "d2"}],
        }
        assert svc._dispatch_reply(dispatch) == "思考中..."

    def test_webhook_accepted(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {"accepted": True, "dispatcher": "webhook"}
        assert svc._dispatch_reply(dispatch) == "思考中..."

    def test_no_device_reason(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {"queued": True, "reason": "para_no_online_codex_device"}
        assert svc._dispatch_reply(dispatch) == "思考中..."

    def test_queued_reason(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {"queued": True, "reason": "other_reason"}
        assert svc._dispatch_reply(dispatch) == "思考中..."

    def test_not_accepted_not_queued(self, tmp_path):
        svc = _make_svc(tmp_path)
        dispatch = {"accepted": False, "queued": False}
        assert svc._dispatch_reply(dispatch) == "思考中..."


# ─────────────── _should_reply_with_cli ─────────────────────────


class TestShouldReplyWithCli:
    def test_chat_mode_true(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("修复 bug", {"mode": "chat"}) is True

    def test_code_mode_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("你好", {"mode": "code"}) is False

    def test_task_keyword_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("请修复登录页面", {}) is False

    def test_plain_question_true(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("今天天气怎么样", {}) is True

    def test_empty_text_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("", {}) is False

    def test_codex_cli_mode_true(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("任何消息", {"mode": "codex_cli"}) is True

    def test_dispatch_mode_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._should_reply_with_cli("你好", {"mode": "dispatch"}) is False


# ─────────────── _upgrade_legacy_dispatcher_row ─────────────────


class TestUpgradeLegacyDispatcherRow:
    def test_already_dispatcher_skips(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": DISPATCHER_MESSAGE_KIND, "role": "system"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_non_assistant_role_skips(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"role": "user", "body": "已接入排比 Para/Codex 多设备调度器"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_body_not_ack_skips(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"role": "assistant", "body": "hello world"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_upgrades_dispatcher_row(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {
            "role": "assistant",
            "body": "已接入排比 Para/Codex 多设备调度器，任务已派发到 1 台设备。任务 ID：abc-123",
        }
        changed = svc._upgrade_legacy_dispatcher_row(row)
        assert changed is True
        assert row["role"] == "system"
        assert row["kind"] == DISPATCHER_MESSAGE_KIND
        assert row.get("task_id") == "abc-123"

    def test_upgrades_without_task_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"role": "assistant", "body": "已进入软件内 Codex 调用队列，等待跨设备调度器接走。"}
        changed = svc._upgrade_legacy_dispatcher_row(row)
        assert changed is True
        assert row.get("task_id") is None or row.get("task_id") == ""


# ─────────────── _para_task_status_reply ────────────────────────


class TestParaTaskStatusReply:
    def _svc(self, tmp_path):
        return _make_svc(tmp_path)

    def test_completed_status(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"id": "t1", "status": "completed", "subTasks": []}
        body = svc._para_task_status_reply(task)
        assert "完成" in body

    def test_merged_status(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"id": "t1", "status": "merged"}
        body = svc._para_task_status_reply(task)
        assert "完成" in body

    def test_failed_status(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"id": "t1", "status": "failed"}
        body = svc._para_task_status_reply(task)
        assert "处理" in body

    def test_merge_conflict_status(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"id": "t1", "status": "merge_conflict"}
        body = svc._para_task_status_reply(task)
        assert "处理" in body

    def test_in_progress_with_subtasks(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {
            "id": "t1",
            "status": "running",
            "subTasks": [
                {"status": "completed", "progress": 100},
                {"status": "pending", "progress": 0},
            ],
        }
        body = svc._para_task_status_reply(task)
        assert "运行中" in body

    def test_failed_subtask_triggers_failed_head(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {
            "id": "t1",
            "status": "running",
            "subTasks": [{"status": "failed"}],
        }
        body = svc._para_task_status_reply(task)
        assert "处理" in body

    def test_no_subtasks_waiting(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"id": "t1", "status": "running"}
        body = svc._para_task_status_reply(task)
        assert "等待" in body

    def test_no_task_id_in_reply(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"status": "completed"}
        body = svc._para_task_status_reply(task)
        assert "任务 ID" not in body


# ─────────────── _result_body ───────────────────────────────────


class TestResultBody:
    def _svc(self, tmp_path):
        return _make_svc(tmp_path)

    def test_with_logs(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"title": "Task A"}
        subtask = {
            "status": "completed",
            "device_name": "dev1",
            "logs": [{"content": "output line"}],
        }
        body = svc._result_body(task, subtask)
        assert "output line" in body

    def test_completed_no_logs(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"title": "Task A"}
        subtask = {"status": "completed", "device_name": "dev1", "logs": []}
        body = svc._result_body(task, subtask)
        assert "已完成" in body

    def test_failed_with_error(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"title": "Task A"}
        subtask = {
            "status": "failed",
            "device_name": "dev1",
            "last_error": "compile error",
            "logs": [],
        }
        body = svc._result_body(task, subtask)
        assert "失败" in body
        assert "compile error" in body

    def test_unknown_status_empty_logs_returns_empty(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"title": "Task A"}
        subtask = {"status": "pending", "device_name": "dev1", "logs": []}
        body = svc._result_body(task, subtask)
        assert body == ""

    def test_dispatcher_logs_filtered(self, tmp_path):
        svc = self._svc(tmp_path)
        task = {"title": "T"}
        subtask = {
            "status": "completed",
            "logs": [
                {"content": "子任务「x」"},
                {"content": "real output"},
            ],
        }
        body = svc._result_body(task, subtask)
        assert "子任务「" not in body
        assert "real output" in body


# ─────────────── _para_prompt / _para_subtask_title ─────────────


class TestParaPromptAndSubtask:
    def _svc(self, tmp_path):
        return _make_svc(tmp_path)

    def test_single_device_prompt(self, tmp_path):
        svc = self._svc(tmp_path)
        req = {"prompt": "修复 bug", "workspace_root": "/repo"}
        prompt = svc._para_prompt(req, {"id": "d1"}, 0, 1)
        assert "请直接完成" in prompt
        assert "/repo" in prompt

    def test_multi_device_prompt(self, tmp_path):
        svc = self._svc(tmp_path)
        req = {"prompt": "修复 bug", "workspace_root": ""}
        prompt = svc._para_prompt(req, {"name": "dev1"}, 0, 3)
        assert "1/3" in prompt

    def test_subtask_title_single(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._para_subtask_title("My Task", 0, 1) == "My Task"

    def test_subtask_title_multi(self, tmp_path):
        svc = self._svc(tmp_path)
        title = svc._para_subtask_title("My Task", 0, 3)
        assert "需求定位与方案" in title

    def test_subtask_title_beyond_labels(self, tmp_path):
        svc = self._svc(tmp_path)
        title = svc._para_subtask_title("My Task", 10, 15)
        assert "工作单元" in title


# ─────────────── _json_response / _error_message ────────────────


class TestJsonResponseAndError:
    def test_valid_json(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.content = b"x"
        resp.json.return_value = {"a": 1}
        assert svc._json_response(resp) == {"a": 1}

    def test_invalid_json_uses_raw(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.content = b"x"
        resp.json.side_effect = ValueError("bad")
        resp.text = "raw text"
        result = svc._json_response(resp)
        assert "raw" in result

    def test_empty_content_returns_empty_dict(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.content = b""
        result = svc._json_response(resp)
        assert result == {}

    def test_non_dict_json_wrapped(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.content = b"x"
        resp.json.return_value = [1, 2, 3]
        result = svc._json_response(resp)
        assert "data" in result

    def test_error_message_priority(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._error_message({"error": "err1"}, "fallback") == "err1"
        assert svc._error_message({"message": "msg1"}, "fallback") == "msg1"
        assert svc._error_message({}, "fallback") == "fallback"


# ─────────────── _dedupe_log_tail ───────────────────────────────


class TestDedupeLogTail:
    def _svc(self, tmp_path):
        return _make_svc(tmp_path)

    def test_deduplicates(self, tmp_path):
        svc = self._svc(tmp_path)
        out = svc._dedupe_log_tail(["a", "b", "a", "c"])
        assert out.count("a") == 1

    def test_max_items(self, tmp_path):
        svc = self._svc(tmp_path)
        logs = [f"item{i}" for i in range(10)]
        out = svc._dedupe_log_tail(logs, max_items=3)
        lines = [l for l in out.split("\n\n") if l]
        assert len(lines) <= 3

    def test_truncates_chars(self, tmp_path):
        svc = self._svc(tmp_path)
        out = svc._dedupe_log_tail(["x" * 1000], max_chars=10)
        assert len(out) <= 10

    def test_empty_list_returns_empty(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._dedupe_log_tail([]) == ""

    def test_empty_strings_skipped(self, tmp_path):
        svc = self._svc(tmp_path)
        assert svc._dedupe_log_tail(["", "  ", "real"]) == "real"


# ─────────────── _build_dispatch_request ────────────────────────


class TestBuildDispatchRequest:
    def test_mobile_source(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r",
            created_at="t",
            user_id=1,
            message="fix",
            context={"source": "mobile_push"},
        )
        assert req["source"] == "xcagi_mobile_im"

    def test_admin_source(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r",
            created_at="t",
            user_id=1,
            message="fix",
            context={"source": "admin_panel"},
        )
        assert req["source"] == "xcagi_admin_im"

    def test_target_devices_non_list_defaults_all(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r",
            created_at="t",
            user_id=1,
            message="fix",
            context={"target_devices": "d1"},
        )
        assert req["target_devices"] == ["all"]

    def test_workspace_root_product_scope_hides_server_path(self, tmp_path, monkeypatch):
        # 信任墙：产品域（默认）绝不把服务端 repo 路径回显给派工，防客户驱动的越权。
        monkeypatch.setenv("MODSTORE_REPO_ROOT", "/my/repo")
        svc = _make_svc(tmp_path)
        req = svc._build_dispatch_request(
            request_id="r",
            created_at="t",
            user_id=1,
            message="fix",
            context={},
        )
        assert req["workspace_root"] == ""
        assert req["scope"] == "product"

    def test_workspace_root_factory_scope_resolves(self, tmp_path):
        from app.domain.app_pure.execution_scope import CapabilityGrant, ExecutionScope

        svc = _make_svc(tmp_path)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "xcmax")
        req = svc._build_dispatch_request(
            request_id="r",
            created_at="t",
            user_id=1,
            message="fix",
            context={},
        )
        assert req["scope"] == "factory"
        assert req["workspace_root"]  # 工厂域解析出真实 workspace 根


# ─────────────── _cli_workspace / _cli_timeout ──────────────────


class TestCliWorkspaceAndTimeout:
    def test_valid_workspace_in_context(self, tmp_path):
        # 信任墙：产品域（默认）忽略客户提供的 workspace_root，一律用隔离临时区（防 path-injection）。
        svc = _make_svc(tmp_path)
        result = svc._cli_workspace({"workspace_root": str(tmp_path)})
        assert result != str(tmp_path)
        assert result == svc._product_ephemeral_workspace()

    def test_invalid_workspace_falls_back(self, tmp_path):
        svc = _make_svc(tmp_path)
        result = svc._cli_workspace({"workspace_root": "/non/existent/path"})
        assert result != "/non/existent/path"

    def test_timeout_valid(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_TIMEOUT_SEC", "60")
        svc = _make_svc(tmp_path)
        assert svc._cli_timeout_seconds() == 60.0

    def test_timeout_invalid_defaults(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_TIMEOUT_SEC", "not_a_number")
        svc = _make_svc(tmp_path)
        assert svc._cli_timeout_seconds() == 180.0

    def test_timeout_clamped_low(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_TIMEOUT_SEC", "1")
        svc = _make_svc(tmp_path)
        assert svc._cli_timeout_seconds() == 15.0

    def test_timeout_clamped_high(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_TIMEOUT_SEC", "999")
        svc = _make_svc(tmp_path)
        assert svc._cli_timeout_seconds() == 999.0


# ─────────────── _sync_para_task_updates ────────────────────────


class TestSyncParaTaskUpdates:
    def test_skips_when_already_in_terminal_with_result(self, tmp_path):
        svc = _make_svc(tmp_path)
        request_id = "req1"
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "task1",
                "task_status": "completed",
                "status": "completed",
                "dispatch_request_id": request_id,
            },
            {
                "user_id": 1,
                "role": "assistant",
                "kind": CODEX_PROFILE.result_kind,
                "task_id": "task1",
                "dispatch_request_id": request_id,
            },
        ]
        with patch.object(svc, "_fetch_para_task", return_value=None) as mock_fetch:
            svc._sync_para_task_updates(user_id=1, rows=rows)
        mock_fetch.assert_not_called()

    def test_fetches_task_for_active_dispatcher_row(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "task1",
                "task_status": "running",
                "status": "running",
                "dispatch_request_id": "req1",
            },
        ]
        with patch.object(svc, "_fetch_para_task", return_value=None):
            # just confirm no error
            svc._sync_para_task_updates(user_id=1, rows=rows)

    def test_stops_after_eight_syncs(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": f"task{i}",
                "task_status": "running",
                "status": "running",
                "dispatch_request_id": f"req{i}",
            }
            for i in range(12)
        ]
        fetch_count = []

        def mock_fetch(task_id):
            fetch_count.append(task_id)
            return None

        with patch.object(svc, "_fetch_para_task", side_effect=mock_fetch):
            svc._sync_para_task_updates(user_id=1, rows=rows)
        assert len(fetch_count) <= 8


# ─────────────── _message_row / _public_message ─────────────────


class TestMessageRowAndPublic:
    def test_message_row_basic(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = svc._message_row(
            user_id=5,
            role="user",
            body="hello",
            created_at="t",
            request_id="r",
            status="sent",
        )
        assert row["user_id"] == 5
        assert row["role"] == "user"
        assert row["body"] == "hello"

    def test_message_row_extra_omits_none(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = svc._message_row(
            user_id=1,
            role="system",
            body="b",
            created_at="t",
            request_id="r",
            status="s",
            extra={"kind": "k", "task_id": None, "empty": ""},
        )
        assert row.get("kind") == "k"
        assert "task_id" not in row
        assert "empty" not in row

    def test_public_message_all_fields(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {
            "id": "x",
            "role": "assistant",
            "body": "b",
            "created_at": "t",
            "status": "s",
            "dispatch_request_id": "r",
            "kind": "k",
            "task_id": "tid",
            "task_status": "ts",
            "subtask_id": "sid",
            "device_name": "dn",
        }
        pub = svc._public_message(row)
        assert pub["task_id"] == "tid"
        assert pub["device_name"] == "dn"

    def test_public_message_missing_fields_default(self, tmp_path):
        svc = _make_svc(tmp_path)
        pub = svc._public_message({})
        assert pub["role"] == "assistant"
        assert pub["body"] == ""
