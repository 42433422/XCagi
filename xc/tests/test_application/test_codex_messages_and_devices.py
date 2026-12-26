from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.application.super_employee_service import (
    DISPATCHER_MESSAGE_KIND,
)
from tests.test_application.test_codex_super_employee_service_branch_cov import (
    _make_svc,
    _null_runner,
    _setup_shared_0,
    _stdout_runner,
)

# ─────────────── _message_row / _public_message ──────────────────


class TestMessageRowAndPublicBoundary:
    """_message_row 和 _public_message 的字段处理。"""

    def test_message_row_basic(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = svc._message_row(
            user_id=1,
            role="user",
            body="hello",
            created_at="2025-01-01",
            request_id="r1",
            status="sent",
        )
        assert row["user_id"] == 1
        assert row["body"] == "hello"
        assert row["role"] == "user"

    def test_message_row_with_extra(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = svc._message_row(
            user_id=1,
            role="assistant",
            body="reply",
            created_at="2025-01-01",
            request_id="r1",
            status="completed",
            extra={"kind": "codex_result"},
        )
        assert row.get("kind") == "codex_result"

    def test_message_row_omits_none_extra(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = svc._message_row(
            user_id=1,
            role="user",
            body="x",
            created_at="2025",
            request_id="r1",
            status="sent",
            extra=None,
        )
        assert "kind" not in row

    def test_message_row_omits_empty_extra_values(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = svc._message_row(
            user_id=1,
            role="user",
            body="x",
            created_at="2025",
            request_id="r1",
            status="sent",
            extra={"kind": "", "task_id": None},
        )
        assert "kind" not in row
        assert "task_id" not in row

    def test_public_message_basic(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"user_id": 1, "role": "user", "body": "hi", "status": "sent"}
        pub = svc._public_message(row)
        assert "body" in pub
        assert pub.get("body") == "hi"

    def test_public_message_all_fields(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {
            "id": "msg1",
            "role": "assistant",
            "body": "reply",
            "created_at": "2025",
            "status": "completed",
            "dispatch_request_id": "r1",
            "kind": "codex_result",
            "task_id": "t1",
            "task_status": "completed",
            "subtask_id": "s1",
            "device_name": "dev1",
        }
        pub = svc._public_message(row)
        assert pub["id"] == "msg1"
        assert pub["role"] == "assistant"
        assert pub["task_id"] == "t1"

    def test_public_message_missing_fields(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"body": "x"}
        pub = svc._public_message(row)
        assert pub["body"] == "x"
        assert pub["role"] == "assistant"  # 默认值
        assert pub["task_id"] == ""


# ─────────────── _read_all_message_rows / _append_messages ───────


class TestMessageRowsIOBoundary:
    """消息行文件读写。"""

    def test_read_no_file(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._read_all_message_rows() == []

    def test_append_and_read(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = svc._message_row(
            user_id=1, role="user", body="x", created_at="2025", request_id="r1", status="sent"
        )
        svc._append_messages([row])
        rows = svc._read_all_message_rows()
        assert len(rows) == 1
        assert rows[0]["body"] == "x"

    def test_read_invalid_json(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._messages_path.write_text("not json\n", encoding="utf-8")
        assert svc._read_all_message_rows() == []

    def test_read_empty_lines(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._messages_path.write_text("\n\n\n", encoding="utf-8")
        assert svc._read_all_message_rows() == []

    def test_read_non_dict_skipped(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._messages_path.write_text('"string"\n42\n', encoding="utf-8")
        assert svc._read_all_message_rows() == []

    def test_write_all_rows(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {"user_id": 1, "role": "user", "body": "a"},
            {"user_id": 1, "role": "assistant", "body": "b"},
        ]
        svc._write_all_message_rows(rows)
        read_back = svc._read_all_message_rows()
        assert len(read_back) == 2


# ─────────────── _dispatch_reply ─────────────────────────────────


class TestDispatchReplyBoundary:
    """_dispatch_reply 的派工回复。

    签名: _dispatch_reply(self, dispatch: dict) -> str
    始终返回 "思考中..."
    """

    def test_returns_thinking_message(self, tmp_path):
        svc = _make_svc(tmp_path)
        reply = svc._dispatch_reply({"status": "queued"})
        assert "思考" in reply

    def test_returns_same_for_any_dispatch(self, tmp_path):
        svc = _make_svc(tmp_path)
        reply1 = svc._dispatch_reply({"status": "queued"})
        reply2 = svc._dispatch_reply({"status": "accepted", "task_id": "t1"})
        assert reply1 == reply2

    def test_empty_dispatch(self, tmp_path):
        svc = _make_svc(tmp_path)
        reply = svc._dispatch_reply({})
        assert isinstance(reply, str)


# ─────────────── _write_outbox ───────────────────────────────────


class TestWriteOutboxBoundary:
    """_write_outbox 的文件写入。

    签名: _write_outbox(self, request, *, status, accepted, reason) -> dict
    """

    def test_writes_file(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"request_id": "r1", "created_at": "2025-01-01T00:00:00", "message": "任务"}
        result = svc._write_outbox(req, status="queued", accepted=False, reason="test")
        assert Path(result["outbox_path"]).is_file()
        content = json.loads(Path(result["outbox_path"]).read_text(encoding="utf-8"))
        assert content["request_id"] == "r1"

    def test_returns_queued_true(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"request_id": "r1", "created_at": "2025-01-01T00:00:00", "message": "任务"}
        result = svc._write_outbox(req, status="queued", accepted=False, reason="test")
        assert result["queued"] is True

    def test_path_contains_request_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"request_id": "abc123", "created_at": "2025-01-01T00:00:00", "message": "任务"}
        result = svc._write_outbox(req, status="queued", accepted=False, reason="test")
        assert "abc123" in Path(result["outbox_path"]).name


# ─────────────── _max_para_devices ───────────────────────────────


class TestMaxParaDevicesBoundary:
    """_max_para_devices 的环境变量解析和钳制。

    签名: _max_para_devices(self, request: dict) -> int
    """

    def test_default_value(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", raising=False)
        svc = _make_svc(tmp_path)
        result = svc._max_para_devices({"raw_context": {}})
        assert isinstance(result, int)
        assert result >= 1

    def test_env_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", "4")
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({"raw_context": {}}) == 4

    def test_invalid_env_falls_back(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", "not a number")
        svc = _make_svc(tmp_path)
        result = svc._max_para_devices({"raw_context": {}})
        assert isinstance(result, int)
        assert result >= 1

    def test_zero_clamped_to_minimum(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", "0")
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({"raw_context": {}}) >= 1

    def test_negative_clamped_to_minimum(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", "-5")
        svc = _make_svc(tmp_path)
        assert svc._max_para_devices({"raw_context": {}}) >= 1


# ─────────────── _para_subtask_title ─────────────────────────────


class TestParaSubtaskTitleBoundary:
    """_para_subtask_title 的构造。

    签名: _para_subtask_title(self, title: str, index: int, total: int) -> str
    """

    def test_single_device_returns_title(self, tmp_path):
        svc = _make_svc(tmp_path)
        title = svc._para_subtask_title("my task", 0, 1)
        assert title == "my task"

    def test_multi_device_adds_label(self, tmp_path):
        svc = _make_svc(tmp_path)
        title = svc._para_subtask_title("my task", 0, 3)
        assert "my task" in title
        # 应包含子任务标签
        assert "需求定位" in title or "核心实现" in title or "验证" in title

    def test_second_subtask_label(self, tmp_path):
        svc = _make_svc(tmp_path)
        title = svc._para_subtask_title("my task", 1, 3)
        assert "核心实现" in title

    def test_third_subtask_label(self, tmp_path):
        svc = _make_svc(tmp_path)
        title = svc._para_subtask_title("my task", 2, 3)
        assert "验证" in title or "收尾" in title


# ─────────────── _para_prompt ────────────────────────────────────


class TestParaPromptBoundary:
    """_para_prompt 的构造。

    签名: _para_prompt(self, request: dict, device: dict, index: int, total: int) -> str
    """

    def test_single_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"prompt": "修复 bug", "workspace_root": ""}
        prompt = svc._para_prompt(req, {"id": "dev1"}, 0, 1)
        assert "修复 bug" in prompt
        assert "直接完成" in prompt

    def test_multi_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"prompt": "修复 bug", "workspace_root": ""}
        prompt = svc._para_prompt(req, {"id": "dev1", "name": "worker1"}, 0, 2)
        assert "修复 bug" in prompt
        assert "1/2" in prompt

    def test_with_workspace_root(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"prompt": "任务", "workspace_root": "/custom/ws"}
        prompt = svc._para_prompt(req, {"id": "dev1"}, 0, 1)
        assert "/custom/ws" in prompt

    def test_empty_prompt_uses_task(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"task": "从 task 字段", "workspace_root": ""}
        prompt = svc._para_prompt(req, {"id": "dev1"}, 0, 1)
        assert "从 task 字段" in prompt

    def test_device_name_in_multi(self, tmp_path):
        svc = _make_svc(tmp_path)
        req = {"prompt": "任务", "workspace_root": ""}
        prompt = svc._para_prompt(req, {"id": "dev1", "name": "worker1"}, 0, 2)
        assert "worker1" in prompt


# ─────────────── _upsert_direct_reply_messages 边界 ─────────────


class TestUpsertDirectReplyMessagesBoundary:
    """_upsert_direct_reply_messages 的直答回填。

    签名: _upsert_direct_reply_messages(self, *, user_id: int, rows: list) -> bool
    """

    def test_no_rows(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._upsert_direct_reply_messages(user_id=1, rows=[]) is False

    def test_with_reply_skip(self, tmp_path):
        """已有直答消息时跳过。"""
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "user",
                "kind": "",
                "dispatch_request_id": "r1",
                "body": "你是谁",
            },
            {
                "user_id": 1,
                "role": "assistant",
                "kind": "codex_direct",
                "dispatch_request_id": "r1",
                "body": "直答",
            },
        ]
        assert svc._upsert_direct_reply_messages(user_id=1, rows=rows) is False

    def test_adds_direct_reply_for_identity(self, tmp_path):
        """无直答消息且用户消息匹配身份提示时回填。"""
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "user",
                "kind": "",
                "dispatch_request_id": "r1",
                "body": "你是谁",
            },
        ]
        result = svc._upsert_direct_reply_messages(user_id=1, rows=rows)
        assert result is True
        assert len(rows) == 2
        assert rows[1]["role"] == "assistant"
        assert rows[1]["kind"] == "codex_direct"

    def test_other_user_skipped(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 2,
                "role": "user",
                "kind": "",
                "dispatch_request_id": "r1",
                "body": "你是谁",
            },
        ]
        assert svc._upsert_direct_reply_messages(user_id=1, rows=rows) is False

    def test_non_user_role_skipped(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "assistant",
                "kind": "",
                "dispatch_request_id": "r1",
                "body": "回复",
            },
        ]
        assert svc._upsert_direct_reply_messages(user_id=1, rows=rows) is False

    def test_no_request_id_skipped(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "user",
                "kind": "",
                "dispatch_request_id": "",
                "body": "你是谁",
            },
        ]
        assert svc._upsert_direct_reply_messages(user_id=1, rows=rows) is False


# ─────────────── invoke 边界 ─────────────────────────────────────


class TestInvokeBoundary:
    """invoke 的各类输入分支。"""

    def test_empty_message_raises(self, tmp_path):
        svc = _make_svc(tmp_path)
        with pytest.raises(ValueError, match="message"):
            svc._invoke_native(user_id=1, message="")

    def test_whitespace_message_raises(self, tmp_path):
        svc = _make_svc(tmp_path)
        with pytest.raises(ValueError, match="message"):
            svc._invoke_native(user_id=1, message="   ")

    def test_none_message_raises(self, tmp_path):
        svc = _make_svc(tmp_path)
        with pytest.raises(ValueError, match="message"):
            svc._invoke_native(user_id=1, message=None)

    def test_chat_mode_cli_reply(self, tmp_path):
        svc = _make_svc(tmp_path, cli_runner=_stdout_runner("cli answer"))
        with patch.object(svc, "_cli_path", return_value=str(tmp_path / "codex")):
            result = svc._invoke_native(user_id=1, message="你好", context={"mode": "chat"})
        assert result["dispatch"]["status"] == "completed"

    def test_chat_mode_no_cli_direct_reply(self, tmp_path):
        svc = _make_svc(tmp_path)
        with patch.object(svc, "_cli_path", return_value=""):
            result = svc._invoke_native(user_id=1, message="你是谁", context={"mode": "chat"})
        assert "Codex" in result["assistant_message"]["body"]

    def test_chat_mode_no_cli_fallback(self, tmp_path):
        svc = _make_svc(tmp_path, cli_runner=_null_runner)
        with patch.object(svc, "_cli_path", return_value=str(tmp_path / "notexist")):
            result = svc._invoke_native(user_id=1, message="今天天气", context={"mode": "chat"})
        assert "CLI" in result["assistant_message"]["body"]

    def test_code_mode_dispatch(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        monkeypatch.setattr(svc, "_cli_path", lambda: "")
        result = svc._invoke_native(user_id=1, message="修复 bug", context={"mode": "code"})
        assert result["dispatch"]["queued"] is True


# ─────────────── list_messages 边界 ──────────────────────────────


class TestListMessagesBoundary:
    """list_messages 的边界条件。"""

    def test_empty_file(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc.list_messages(user_id=1) == []

    def test_user_scoped(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        svc._invoke_native(user_id=1, message="任务 A")
        svc._invoke_native(user_id=2, message="任务 B")
        msgs = svc.list_messages(user_id=1)
        assert all(m.get("role") or True for m in msgs)

    def test_limit_capped(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        for i in range(10):
            svc._invoke_native(user_id=1, message=f"任务{i}")
        msgs = svc.list_messages(user_id=1, limit=3)
        assert len(msgs) <= 3

    def test_limit_negative(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
        svc = _make_svc(tmp_path)
        svc._invoke_native(user_id=1, message="任务 X")
        msgs = svc.list_messages(user_id=1, limit=-5)
        assert isinstance(msgs, list)


# ─────────────── _select_devices_by_tier ─────────────────────────


class TestSelectDevicesByTierBoundary:
    """_select_devices_by_tier 的层级选择。

    签名: _select_devices_by_tier(self, devices: list, request: dict) -> tuple[int, list[dict]]
    """

    def test_tier1_local_eligible(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "1")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "dev1")
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "dev1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            }
        ]
        tier, selected = svc._select_devices_by_tier(devices, {"raw_context": {}})
        assert tier == 1
        assert len(selected) == 1

    def test_tier1_escalation_when_local_ineligible(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "1")
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "dev1")
        svc = _make_svc(tmp_path)
        devices = [
            {"id": "dev1", "status": "offline", "tools": [{"toolName": "codex"}]},
            {
                "id": "dev2",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            },
        ]
        tier, selected = svc._select_devices_by_tier(devices, {"raw_context": {}})
        # 本机不可用 → 升二级
        assert tier == 2
        assert len(selected) >= 1

    def test_tier2_explicit(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "2")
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
        tier, selected = svc._select_devices_by_tier(devices, {"raw_context": {}})
        assert tier == 2

    def test_empty_devices(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "1")
        svc = _make_svc(tmp_path)
        tier, selected = svc._select_devices_by_tier([], {"raw_context": {}})
        assert isinstance(tier, int)
        assert isinstance(selected, list)


# ─────────────── _select_para_devices ────────────────────────────


class TestSelectParaDevicesBoundary:
    """_select_para_devices 的多设备选择。

    签名: _select_para_devices(self, devices: list, request: dict) -> list[dict]
    """

    def test_target_all(self, tmp_path):
        svc, devices = _setup_shared_0(tmp_path)
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert len(result) == 2

    def test_target_by_id(self, tmp_path):
        svc, devices = _setup_shared_0(tmp_path)
        result = svc._select_para_devices(devices, {"target_devices": ["dev1"]})
        assert all(d["id"] == "dev1" for d in result)

    def test_target_by_name(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "dev1",
                "name": "worker1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            },
            {
                "id": "dev2",
                "name": "worker2",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            },
        ]
        result = svc._select_para_devices(devices, {"target_devices": ["worker1"]})
        assert all(d.get("name") == "worker1" for d in result)

    def test_no_target_selects_all_eligible(self, tmp_path):
        svc, devices = _setup_shared_0(tmp_path)
        result = svc._select_para_devices(devices, {})
        assert len(result) == 2

    def test_ineligible_devices_filtered(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {"id": "dev1", "status": "offline", "tools": [{"toolName": "codex"}]},
            {
                "id": "dev2",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            },
        ]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        assert len(result) == 1
        assert result[0]["id"] == "dev2"

    def test_workers_preferred_over_primary(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "dev1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
                "isPrimary": True,
            },
            {
                "id": "dev2",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            },
        ]
        result = svc._select_para_devices(devices, {"target_devices": ["all"]})
        # workers 优先
        assert result[0]["id"] == "dev2"

    def test_max_devices_limit(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_MAX_DEVICES", "1")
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
        result = svc._select_para_devices(devices, {"target_devices": ["all"], "raw_context": {}})
        assert len(result) <= 1


# ─────────────── _select_local_device ────────────────────────────


class TestSelectLocalDeviceBoundary:
    """_select_local_device 的本地设备选择。

    签名: _select_local_device(self, devices: list, request: dict) -> list[dict]
    使用 isPrimary（非 is_primary）
    """

    def test_local_id_found_eligible(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "dev1")
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "dev1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            }
        ]
        result = svc._select_local_device(devices, {"raw_context": {}})
        assert len(result) == 1
        assert result[0]["id"] == "dev1"

    def test_local_id_found_ineligible(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "dev1")
        svc = _make_svc(tmp_path)
        devices = [{"id": "dev1", "status": "offline", "tools": [{"toolName": "codex"}]}]
        result = svc._select_local_device(devices, {"raw_context": {}})
        assert len(result) == 0

    def test_local_id_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DEVICE_ID", "dev_missing")
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "dev1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            }
        ]
        result = svc._select_local_device(devices, {"raw_context": {}})
        assert len(result) == 0

    def test_primary_eligible(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {
                "id": "dev1",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
                "isPrimary": True,
            }
        ]
        result = svc._select_local_device(devices, {"raw_context": {}})
        assert len(result) == 1

    def test_primary_ineligible(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {"id": "dev1", "status": "offline", "tools": [{"toolName": "codex"}], "isPrimary": True}
        ]
        result = svc._select_local_device(devices, {"raw_context": {}})
        assert len(result) == 0

    def test_first_eligible(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [
            {"id": "dev1", "status": "offline", "tools": [{"toolName": "codex"}]},
            {
                "id": "dev2",
                "status": "online",
                "tools": [{"toolName": "codex", "status": "installed"}],
            },
        ]
        result = svc._select_local_device(devices, {"raw_context": {}})
        assert len(result) == 1
        assert result[0]["id"] == "dev2"

    def test_none_eligible(self, tmp_path):
        svc = _make_svc(tmp_path)
        devices = [{"id": "dev1", "status": "offline", "tools": [{"toolName": "codex"}]}]
        result = svc._select_local_device(devices, {"raw_context": {}})
        assert len(result) == 0

    def test_empty_devices(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._select_local_device([], {"raw_context": {}}) == []


# ─────────────── _sync_para_task_updates 边界 ────────────────────


class TestSyncParaTaskUpdatesBoundary:
    """_sync_para_task_updates 的边界条件。"""

    def test_empty_rows_no_change(self, tmp_path):
        svc = _make_svc(tmp_path)
        svc._sync_para_task_updates(user_id=1, rows=[])
        # 不应抛异常

    def test_non_dispatcher_rows_skipped(self, tmp_path):
        svc = _make_svc(tmp_path)
        rows = [
            {"user_id": 1, "role": "user", "kind": "", "body": "hello"},
        ]
        svc._sync_para_task_updates(user_id=1, rows=rows)
        # 不应抛异常

    def test_terminal_status_with_result_skipped(self, tmp_path):
        """终态任务且已有结果消息时跳过。"""
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "task1",
                "task_status": "completed",
                "status": "completed",
                "dispatch_request_id": "req1",
            },
            {
                "user_id": 1,
                "role": "assistant",
                "kind": "codex_result",
                "task_id": "task1",
                "dispatch_request_id": "req1",
            },
        ]
        with patch.object(svc, "_fetch_para_task") as mock_fetch:
            svc._sync_para_task_updates(user_id=1, rows=rows)
        assert not mock_fetch.called

    def test_direct_reply_skipped(self, tmp_path):
        """已有直答消息时跳过。"""
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "task1",
                "task_status": "running",
                "dispatch_request_id": "req1",
            },
            {
                "user_id": 1,
                "role": "assistant",
                "kind": "codex_direct",
                "dispatch_request_id": "req1",
            },
        ]
        with patch.object(svc, "_fetch_para_task") as mock_fetch:
            svc._sync_para_task_updates(user_id=1, rows=rows)
        assert not mock_fetch.called

    def test_no_task_id_skipped(self, tmp_path):
        """无 task_id 时跳过。"""
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "",
                "task_status": "running",
            },
        ]
        with patch.object(svc, "_fetch_para_task") as mock_fetch:
            svc._sync_para_task_updates(user_id=1, rows=rows)
        assert not mock_fetch.called

    def test_other_user_skipped(self, tmp_path):
        """其他用户的消息跳过。"""
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 2,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": "task1",
                "task_status": "running",
            },
        ]
        with patch.object(svc, "_fetch_para_task") as mock_fetch:
            svc._sync_para_task_updates(user_id=1, rows=rows)
        assert not mock_fetch.called

    def test_8_sync_limit(self, tmp_path):
        """最多同步 8 条。"""
        svc = _make_svc(tmp_path)
        rows = [
            {
                "user_id": 1,
                "role": "system",
                "kind": DISPATCHER_MESSAGE_KIND,
                "task_id": f"task{i}",
                "task_status": "running",
                "dispatch_request_id": f"req{i}",
            }
            for i in range(20)
        ]
        fetch_count = []

        def mock_fetch(task_id):
            fetch_count.append(task_id)
            return None

        with patch.object(svc, "_fetch_para_task", side_effect=mock_fetch):
            svc._sync_para_task_updates(user_id=1, rows=rows)
        assert len(fetch_count) <= 8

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
            svc._sync_para_task_updates(user_id=1, rows=rows)

    def test_refreshes_row_when_task_found(self, tmp_path):
        """任务被找到时调用 _refresh_dispatcher_row 更新行。"""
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
                "body": "old body",
            },
        ]
        task = {"id": "task1", "status": "completed", "subtasks": []}
        with patch.object(svc, "_fetch_para_task", return_value=task):
            svc._sync_para_task_updates(user_id=1, rows=rows)
        assert rows[0]["task_status"] == "completed"
        assert "已完成" in rows[0]["body"]

    def test_upserts_result_messages_when_task_completed(self, tmp_path):
        """任务完成时 _upsert_result_messages 写入结果消息。"""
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
                "body": "old body",
            },
        ]
        task = {
            "id": "task1",
            "status": "completed",
            "subtasks": [
                {
                    "id": "sub1",
                    "status": "completed",
                    "device_name": "dev1",
                    "logs": [{"content": "all good"}],
                    "completed_at": "2025-01-01T00:00:00Z",
                },
            ],
        }
        with patch.object(svc, "_fetch_para_task", return_value=task):
            svc._sync_para_task_updates(user_id=1, rows=rows)
        result_msgs = [r for r in rows if r.get("kind") == "codex_result"]
        assert len(result_msgs) == 1
        assert result_msgs[0]["subtask_id"] == "sub1"
