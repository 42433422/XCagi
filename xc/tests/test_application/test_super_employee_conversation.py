from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.application.super_employee.cli import CliExecutionError
from app.application.super_employee_service import (
    CLAUDE_PROFILE,
    DISPATCHER_MESSAGE_KIND,
)
from app.domain.app_pure.execution_scope import (
    CapabilityGrant,
    ExecutionScope,
)
from tests.pure_builders import super_employee_request as _make_request
from tests.test_application.test_super_employee_service_branch_cov import (
    _make_svc,
    _mock_response,
    _stdout_runner,
)

# ───────────────────── _para_prompt / _para_subtask_title / _max_para_devices ─────────────────────


class TestParaPrompt:
    def test_single_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = _make_request(prompt="做一件事")
        out = svc._para_prompt(req, {"id": "d1"}, 0, 1)
        assert "请直接完成该任务" in out
        assert "做一件事" in out

    def test_multi_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = _make_request(prompt="做一件事")
        out = svc._para_prompt(req, {"id": "d1", "name": "设备A"}, 1, 2)
        assert "你是第 2/2 台 Codex 工作设备" in out
        assert "设备A" in out

    def test_workspace_root_appended(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = _make_request(prompt="做一件事", workspace_root="/srv/repo")
        out = svc._para_prompt(req, {"id": "d1"}, 0, 1)
        assert "管理端来源工作区：/srv/repo" in out


class TestParaSubtaskTitle:
    def test_single_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._para_subtask_title("任务", 0, 1) == "任务"

    def test_with_label(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._para_subtask_title("任务", 0, 3) == "需求定位与方案：任务"

    def test_index_out_of_range(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._para_subtask_title("任务", 10, 11) == "工作单元 11：任务"


class TestMaxParaDevices:
    def test_from_raw_context(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices(_make_request(raw_context={"max_devices": 5})) == 5

    def test_from_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", "4")
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices(_make_request()) == 4

    def test_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", raising=False)
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices(_make_request()) == 3

    def test_invalid_falls_back(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices(_make_request(raw_context={"max_devices": "oops"})) == 3

    def test_clamped(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices(_make_request(raw_context={"max_devices": 99})) == 8
        # 负数是 truthy → 触发 max(1, ...) 下界钳制
        assert svc._max_para_devices(_make_request(raw_context={"max_devices": -5})) == 1
        # 0 是 falsy → 被 `or 3` 兜底为默认值
        assert svc._max_para_devices(_make_request(raw_context={"max_devices": 0})) == 3


# ───────────────────── _json_response / _error_message / _dispatch_reply ─────────────────────


class TestJsonResponse:
    def test_valid_dict(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = _mock_response(status_code=200, json_data={"a": 1})
        assert svc._json_response(resp) == {"a": 1}

    def test_value_error_falls_to_raw(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = MagicMock()
        resp.content = b"not json"
        resp.text = "not json"
        resp.json.side_effect = ValueError("bad")
        body = svc._json_response(resp)
        assert body == {"raw": "not json"}

    def test_non_dict_wrapped(self, tmp_path):
        svc = _make_svc(tmp_path)
        resp = _mock_response(status_code=200, json_data=[1, 2])
        assert svc._json_response(resp) == {"data": [1, 2]}


class TestErrorMessage:
    def test_error_field(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._error_message({"error": "boom"}, "fallback") == "boom"

    def test_message_field(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._error_message({"message": "oops"}, "fallback") == "oops"

    def test_fallback(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._error_message({}, "fallback") == "fallback"


class TestDispatchReply:
    def test_returns_thinking(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._dispatch_reply({}) == "思考中..."


# ───────────────────── _para_task_status_reply / _result_body ─────────────────────


class TestParaTaskStatusReply:
    def test_completed(self, tmp_path):
        svc = _make_svc(tmp_path)
        out = svc._para_task_status_reply({"id": "t1", "status": "completed"})
        assert "已完成" in out
        assert "任务 ID：t1" in out

    def test_failed(self, tmp_path):
        svc = _make_svc(tmp_path)
        out = svc._para_task_status_reply({"id": "t1", "status": "failed"})
        assert "需要处理" in out

    def test_failed_via_subtask(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"id": "t1", "status": "running", "subTasks": [{"status": "failed"}]}
        out = svc._para_task_status_reply(task)
        assert "需要处理" in out

    def test_running_with_progress(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {
            "id": "t1",
            "status": "running",
            "subTasks": [
                {"status": "completed", "progress": 50},
                {"status": "running", "progress": 100},
            ],
        }
        out = svc._para_task_status_reply(task)
        assert "运行中" in out
        assert "1/2" in out

    def test_created(self, tmp_path):
        svc = _make_svc(tmp_path)
        out = svc._para_task_status_reply({"id": "t1", "status": "pending"})
        assert "已创建" in out


class TestResultBody:
    def test_with_tail(self, tmp_path):
        svc = _make_svc(tmp_path)
        subtask = {
            "device_name": "dev1",
            "title": "子任",
            "status": "completed",
            "logs": [{"content": "日志内容"}],
        }
        out = svc._result_body({"title": "总任务"}, subtask)
        assert "dev1 / 子任" in out
        assert "日志内容" in out

    def test_completed_no_logs(self, tmp_path):
        svc = _make_svc(tmp_path)
        subtask = {"device_name": "dev1", "status": "completed", "logs": []}
        out = svc._result_body({"title": "总任务"}, subtask)
        assert "已完成该子任务" in out

    def test_failed_with_error(self, tmp_path):
        svc = _make_svc(tmp_path)
        subtask = {"device_id": "d1", "status": "failed", "last_error": "boom", "logs": []}
        out = svc._result_body({"title": "总任务"}, subtask)
        assert "执行失败" in out
        assert "boom" in out

    def test_skips_dispatcher_logs(self, tmp_path):
        svc = _make_svc(tmp_path)
        subtask = {
            "device_name": "dev1",
            "status": "completed",
            "logs": [{"content": "子任务「x」派发"}, {"content": "真实结果"}],
        }
        out = svc._result_body({"title": "总任务"}, subtask)
        assert "真实结果" in out
        assert "子任务「x」" not in out


class TestTaskSubtasks:
    def test_subtasks_list(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._task_subtasks({"subTasks": [{"id": "s1"}, "skip"]}) == [{"id": "s1"}]

    def test_subtasks_lowercase(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._task_subtasks({"subtasks": [{"id": "s1"}]}) == [{"id": "s1"}]

    def test_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._task_subtasks({}) == []


# ───────────────────── _sync_para_task_updates ─────────────────────


class TestSyncParaTaskUpdates:
    def test_no_dispatcher_rows_no_change(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [{"user_id": 1, "role": "user", "kind": "", "dispatch_request_id": "r1"}]
        with patch.object(svc, "_write_all_message_rows") as write:
            svc._sync_para_task_updates(user_id=1, rows=rows)
        write.assert_not_called()

    def test_terminal_status_with_result_skips_fetch(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "t1",
                "task_status": "completed",
                "status": "completed",
                "dispatch_request_id": "r1",
            },
            # 已有 result 消息 → result_task_ids 含 t1 → 终态则跳过 fetch
            {
                "user_id": 1,
                "role": "assistant",
                "kind": svc._p.result_kind,
                "task_id": "t1",
                "dispatch_request_id": "r1",
            },
        ]
        with patch.object(svc, "_fetch_para_task") as fetch:
            svc._sync_para_task_updates(user_id=1, rows=rows)
        fetch.assert_not_called()

    def test_fetches_and_writes_when_changed(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "t1",
                "task_status": "",
                "status": "queued",
                "dispatch_request_id": "r1",
                "body": "x",
            }
        ]
        task = {"id": "t1", "status": "running"}
        with (
            patch.object(svc, "_fetch_para_task", return_value=task),
            patch.object(svc, "_refresh_dispatcher_row", return_value=True),
            patch.object(svc, "_upsert_result_messages", return_value=False),
            patch.object(svc, "_write_all_message_rows") as write,
        ):
            svc._sync_para_task_updates(user_id=1, rows=rows)
        write.assert_called_once()


# ───────────────────── _upgrade_legacy_dispatcher_row ─────────────────────


class TestUpgradeLegacyDispatcherRow:
    def test_already_dispatcher_kind(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": DISPATCHER_MESSAGE_KIND, "role": "assistant"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_not_assistant_role(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "user", "body": "多设备调度器已派发"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_not_ack_body(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "assistant", "body": "普通回复"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_upgrade_with_task_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "assistant", "body": "多设备调度器，任务 ID：abc1234567"}
        changed = svc._upgrade_legacy_dispatcher_row(row)
        assert changed is True
        assert row["role"] == "system"
        assert row["kind"] == DISPATCHER_MESSAGE_KIND
        assert row["task_id"] == "abc1234567"

    def test_upgrade_without_task_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "assistant", "body": "调用队列已满", "task_id": "existing"}
        changed = svc._upgrade_legacy_dispatcher_row(row)
        assert changed is True
        assert "existing" in row["task_id"]


# ───────────────────── _upsert_direct_reply_messages ─────────────────────


class TestUpsertDirectReplyMessages:
    def test_appends_canned_reply(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [{"user_id": 1, "role": "user", "dispatch_request_id": "r1", "body": "你好"}]
        changed = svc._upsert_direct_reply_messages(user_id=1, rows=rows)
        assert changed is True
        assert len(rows) == 2
        assert rows[1]["kind"] == "codex_direct"

    def test_existing_reply_skips(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {"user_id": 1, "role": "user", "dispatch_request_id": "r1", "body": "你好"},
            {
                "user_id": 1,
                "role": "assistant",
                "dispatch_request_id": "r1",
                "kind": "codex_direct",
            },
        ]
        changed = svc._upsert_direct_reply_messages(user_id=1, rows=rows)
        assert changed is False
        assert len(rows) == 2

    def test_missing_reply_does_not_start_a_cli_call(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {"user_id": 1, "role": "user", "dispatch_request_id": "r1", "body": "随便聊点什么"},
            {"user_id": 1, "role": "user", "dispatch_request_id": "r2", "body": "再聊点别的"},
        ]
        with patch.object(
            svc, "_compose_direct_chat_reply", return_value=("cli 回填", "codex_cli")
        ) as compose:
            changed = svc._upsert_direct_reply_messages(user_id=1, rows=rows)
        compose.assert_not_called()
        assert changed is False
        assert len(rows) == 2


# ───────────────────── _direct_reply_body 各类提示 ─────────────────────


class TestDirectReplyBody:
    def test_identity(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert "我是" in svc._direct_reply_body("你是谁")

    def test_help(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert "开发任务" in svc._direct_reply_body("你能做什么")

    def test_greeting(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert "我在" in svc._direct_reply_body("你好")

    def test_slow_prompt(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert "慢是因为" in svc._direct_reply_body("为什么这么慢")

    def test_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._direct_reply_body("  ") == ""


# ───────────────────── _compose_direct_chat_reply ─────────────────────


class TestComposeDirectChatReply:
    def test_canned_wins(self, tmp_path):
        svc = _make_svc(tmp_path)
        body, dispatcher = svc._compose_direct_chat_reply("你是谁", {})
        assert dispatcher == "codex_direct"

    def test_cli_body(self, tmp_path):
        svc = _make_svc(tmp_path)
        with (
            patch.object(svc, "_direct_reply_body", return_value=""),
            patch.object(svc, "_cli_reply_body", return_value="cli 结果"),
        ):
            body, dispatcher = svc._compose_direct_chat_reply("随意", {})
        assert dispatcher == "codex_cli"
        assert body == "cli 结果"

    def test_fallback_message(self, tmp_path):
        svc = _make_svc(tmp_path)
        with (
            patch.object(svc, "_direct_reply_body", return_value=""),
            patch.object(svc, "_cli_reply_body", return_value=""),
        ):
            body, dispatcher = svc._compose_direct_chat_reply("随意", {})
        assert body == ""
        assert dispatcher == "codex_cli"


# ───────────────────── _apply_scope_to_cmd / _conversation_cmd ─────────────────────


class TestApplyScopeToCmd:
    def test_empty_cmd(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._apply_scope_to_cmd([]) == []

    def test_factory_scope_unchanged(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "xcmax")
        cmd = ["codex", "--print"]
        assert svc._apply_scope_to_cmd(cmd) == cmd

    def test_non_claude_unchanged(self, tmp_path):
        svc = _make_svc(tmp_path)  # codex
        cmd = ["codex", "--print"]
        assert svc._apply_scope_to_cmd(cmd) == cmd

    def test_relay_trusted_unchanged(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        svc._relay_cli_trusted = True
        cmd = ["claude", "--print"]
        assert svc._apply_scope_to_cmd(cmd) == cmd

    def test_claude_product_restricts(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        svc._grant = CapabilityGrant(ExecutionScope.PRODUCT, None)
        cmd = ["claude", "--permission-mode", "acceptEdits", "hello"]
        out = svc._apply_scope_to_cmd(cmd)
        assert "--permission-mode" in out
        assert "default" in out
        assert "--disallowedTools" in out
        assert out[-1] == "hello"


class TestConversationCmd:
    def test_without_resume(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        cmd = svc._conversation_cmd("/cli", "prompt", None)
        assert "--resume" not in cmd
        assert cmd[-1] == "prompt"

    def test_with_resume(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        cmd = svc._conversation_cmd("/cli", "prompt", "sess-1")
        assert "--resume" in cmd
        assert "sess-1" in cmd


# ───────────────────── _run_conversation_turn ─────────────────────


class TestRunConversationTurn:
    @pytest.fixture(autouse=True)
    def _isolate_session_store(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "app.application.super_employee_service.get_app_data_dir",
            lambda: str(tmp_path),
        )

    def test_success(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        with (
            patch.object(
                svc,
                "_run_cli_idle",
                return_value=(0, '{"type":"result","result":"ok","session_id":"s1"}', "", ""),
            ),
            patch.object(svc, "_session_get", return_value={}),
            patch.object(svc, "_session_set") as sset,
        ):
            result = svc._run_conversation_turn("/cli", "hello", {})
        assert result == "ok"
        sset.assert_called_once()

    def test_idle_killed(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        with (
            patch.object(svc, "_run_cli_idle", return_value=(0, "", "", "idle:180")),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._run_conversation_turn("/cli", "hello", {})
        assert error.value.receipt["termination_reason"] == "idle:180"

    def test_hardcap_killed(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        with (
            patch.object(svc, "_run_cli_idle", return_value=(0, "", "", "hardcap:3600")),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._run_conversation_turn("/cli", "hello", {})
        assert error.value.receipt["termination_reason"] == "hardcap:3600"

    def test_returncode_failure(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        with (
            patch.object(svc, "_run_cli_idle", return_value=(2, "", "stderr text", "")),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._run_conversation_turn("/cli", "hello", {})
        assert error.value.receipt["exit_code"] == 2
        assert error.value.receipt["stderr"] == ""
        assert error.value.receipt["outcome"] == "unknown"
        assert "stderr text" not in error.value.body
        assert "stderr text" not in json.dumps(error.value.event())

    def test_resume_without_success_receipt_is_not_replayed(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        with (
            patch.object(svc, "_session_get", return_value={"session_id": "old-sess"}),
            patch.object(
                svc,
                "_run_cli_idle",
                side_effect=[
                    (0, "no conversation found", "", ""),
                    (0, '{"type":"result","result":"retried","session_id":"new"}', "", ""),
                ],
            ) as run,
            patch.object(svc, "_session_set") as sset,
            pytest.raises(CliExecutionError),
        ):
            svc._run_conversation_turn("/cli", "hello", {})
        run.assert_called_once()
        sset.assert_not_called()

    def test_cli_oserror(self, tmp_path):
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE)
        with (
            patch.object(svc, "_run_cli_idle", side_effect=OSError("no cli")),
            pytest.raises(CliExecutionError) as error,
        ):
            svc._run_conversation_turn("/cli", "hello", {})
        assert error.value.receipt["success"] is False


# ───────────────────── _cli_workspace 相关 ─────────────────────


class TestCliWorkspace:
    def test_factory_uses_registry(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_FACTORY_CAPABILITY_TOKEN", "secret")
        svc = _make_svc(tmp_path)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "xcmax")
        with patch("app.application.super_employee_service.get_workspace_registry") as reg:
            fake_reg = MagicMock()
            fake_reg.get.return_value = MagicMock()
            fake_reg.checkout.return_value = Path(str(tmp_path / "ws"))
            reg.return_value = fake_reg
            cwd = svc._cli_workspace({})
            assert cwd == str(tmp_path / "ws")

    @pytest.mark.parametrize("failure_point", ["get", "checkout"])
    def test_factory_workspace_error_never_falls_back(self, tmp_path, failure_point):
        from app.application.workspaces import WorkspaceError

        svc = _make_svc(tmp_path)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "assigned")
        with patch("app.application.super_employee_service.get_workspace_registry") as reg:
            fake_reg = MagicMock()
            fake_reg.get.return_value = MagicMock(root=tmp_path / "assigned")
            getattr(fake_reg, failure_point).side_effect = WorkspaceError("private diagnostic")
            reg.return_value = fake_reg
            with pytest.raises(CliExecutionError) as error:
                svc._cli_workspace({"request_id": "original-task"})
        fake_reg.get.assert_called_once_with("assigned")
        if failure_point == "get":
            fake_reg.checkout.assert_not_called()
        else:
            fake_reg.checkout.assert_called_once_with(
                fake_reg.get.return_value, task_id="original-task"
            )
        assert error.value.receipt["error_code"] == "development_workspace_unavailable"
        assert error.value.receipt["execution_started"] is False
        assert error.value.receipt["reconciliation_required"] is False
        assert "private diagnostic" not in json.dumps(error.value.receipt)

    def test_product_ephemeral(self, tmp_path):
        svc = _make_svc(tmp_path)
        cwd = svc._cli_workspace({})
        assert "xcmax_product_scratch" in cwd

    def test_relay_real_workspace(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_relay_real_workspace", return_value="/real/repo"):
            assert svc._cli_workspace({"force_cli_direct": True}) == "/real/repo"


class TestFactoryWorkspaceRoot:
    def test_resolves_root(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "xcmax")
        with patch("app.application.super_employee_service.get_workspace_registry") as reg:
            fake_reg = MagicMock()
            fake_reg.get.return_value = MagicMock(root=Path("/repo/root"))
            reg.return_value = fake_reg
            assert svc._factory_workspace_root() == "/repo/root"

    def test_workspace_error_returns_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._grant = CapabilityGrant(ExecutionScope.FACTORY, "unknown")
        with patch("app.application.super_employee_service.get_workspace_registry") as reg:
            from app.application.workspaces import WorkspaceError

            fake_reg = MagicMock()
            fake_reg.get.side_effect = WorkspaceError("boom")
            reg.return_value = fake_reg
            assert svc._factory_workspace_root() == ""


class TestProductEphemeralWorkspace:
    def test_returns_scratch_path(self, tmp_path):
        svc = _make_svc(tmp_path)
        cwd = svc._product_ephemeral_workspace()
        assert "xcmax_product_scratch" in cwd
        assert Path(cwd).exists()


class TestRelayRealWorkspace:
    def test_not_relay(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._relay_real_workspace({"source": "admin"}) == ""

    def test_relay_force_direct(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._relay_cli_trusted = True
        with patch(
            "app.application.super_employee_service.resolve_verified_relay_workspace_root",
            return_value="/relay/root",
        ):
            assert svc._relay_real_workspace({"force_cli_direct": True}) == "/relay/root"

    def test_relay_mobile_source(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._relay_cli_trusted = True
        with patch(
            "app.application.super_employee_service.resolve_verified_relay_workspace_root",
            return_value="/relay/root",
        ):
            assert svc._relay_real_workspace({"source": "mobile_relay"}) == "/relay/root"


# ───────────────────── _clean_cli_stdout ─────────────────────


class TestCleanCliStdout:
    def test_removes_junk_lines(self, tmp_path):
        svc = _make_svc(tmp_path)
        out = svc._clean_cli_stdout("codex\n123,456\ntokens used\nreal line\n")
        assert out == "real line"

    def test_removes_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._clean_cli_stdout("  \n\n") == ""

    def test_keeps_meaningful(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._clean_cli_stdout("第一行\n第二行") == "第一行\n第二行"


# ───────────────────── _cli_reply_body dev-loop 分支 ─────────────────────


class TestCliReplyBody:
    def test_disabled_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "off")
        svc = _make_svc(tmp_path)
        assert svc._cli_reply_body("你好", {}) == ""

    def test_no_cli_path_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            assert svc._cli_reply_body("你好", {}) == ""

    def test_chat_goes_to_cli_once(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("chat answer"))
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=False),
        ):
            result = svc._cli_reply_body("你好", {"mode": "chat"})
        assert "chat answer" in result

    def test_task_no_dev_loop_goes_to_cli_once(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("work answer"))
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=True),
            patch.object(svc, "_dev_loop_enabled", return_value=False),
        ):
            result = svc._cli_reply_body("修复 bug", {"mode": "code"})
        assert "work answer" in result

    def test_task_dev_loop_runs(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/codex"),
            patch.object(svc, "_is_task_intent", return_value=True),
            patch.object(svc, "_dev_loop_enabled", return_value=True),
            patch.object(svc, "_run_dev_task_loop", return_value="loop done"),
        ):
            result = svc._cli_reply_body("修复 bug", {"mode": "code"})
        assert result == "loop done"

    def test_conversation_mode_for_stream_json(self, tmp_path, monkeypatch):
        # claude 生产路径（stream-json + 真实 runner + conversation 开启）→ 走会话
        monkeypatch.setenv("XCMAX_CLAUDE_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/claude"),
            patch.object(svc, "_conversation_mode_enabled", return_value=True),
            patch.object(svc, "_run_conversation_turn", return_value="会话回复"),
        ):
            result = svc._cli_reply_body("你好", {"mode": "chat"})
        assert result == "会话回复"

    def test_force_cli_direct_skips_conversation(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "1")
        svc = _make_svc(tmp_path, profile=CLAUDE_PROFILE, cli_runner=subprocess.run)
        with (
            patch.object(svc, "_cli_path", return_value="/fake/claude"),
            patch.object(svc, "_is_task_intent", return_value=True),
            patch.object(svc, "_dev_loop_enabled", return_value=True),
            patch.object(svc, "_run_dev_task_loop", return_value="devloop"),
        ):
            result = svc._cli_reply_body("修复 bug", {"mode": "code", "force_cli_direct": True})
        assert result == "devloop"


# ───────────────────── _prepare_persistent_worktree ─────────────────────


class TestPreparePersistentWorktree:
    def test_reuse_existing_worktree(self, tmp_path):
        svc = _make_svc(tmp_path)
        wt = tmp_path / "wt"
        (wt / ".git").mkdir(parents=True)
        base_ref = MagicMock()
        base_ref.stdout = "sha123\n"
        state = subprocess.CompletedProcess([], 0, "", "")
        checkout = MagicMock()
        checkout.returncode = 0
        with patch.object(svc, "_git", side_effect=[base_ref, state, checkout]) as git:
            result = svc._prepare_persistent_worktree(str(tmp_path), str(wt), "branch")
        assert result == (str(wt), "branch")
        assert all(call.args[1] not in {"reset", "clean"} for call in git.call_args_list)

    def test_create_new_worktree(self, tmp_path):
        svc = _make_svc(tmp_path)
        wt = tmp_path / "new-wt"
        base_ref = MagicMock()
        base_ref.stdout = "sha123\n"
        prune = MagicMock()
        prune.returncode = 0
        add = MagicMock()
        add.returncode = 0
        add.stderr = ""
        add.stdout = ""
        with patch.object(svc, "_git", side_effect=[base_ref, prune, add]):
            result = svc._prepare_persistent_worktree(str(tmp_path), str(wt), "branch")
        assert result == (str(wt), "branch")

    def test_create_fails_returns_none(self, tmp_path):
        svc = _make_svc(tmp_path)
        wt = tmp_path / "new-wt"
        base_ref = MagicMock()
        base_ref.stdout = "sha123\n"
        prune = MagicMock()
        prune.returncode = 0
        add = MagicMock()
        add.returncode = 1
        add.stderr = "error"
        add.stdout = ""
        with patch.object(svc, "_git", side_effect=[base_ref, prune, add]):
            assert svc._prepare_persistent_worktree(str(tmp_path), str(wt), "branch") is None

    def test_exception_returns_none(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_git", side_effect=OSError("crash")):
            assert (
                svc._prepare_persistent_worktree(str(tmp_path), str(tmp_path / "wt"), "branch")
                is None
            )
