from __future__ import annotations

from app.application.super_employee_service import (
    DISPATCHER_MESSAGE_KIND,
)
from tests.test_application.test_codex_super_employee_service_branch_cov import (
    _make_svc,
)

# ─────────────── _resolve_para_tier 边界 ─────────────────────────


class TestResolveParaTierBoundary:
    """_resolve_para_tier 的层级解析。

    签名: _resolve_para_tier(self, request: dict) -> int
    环境变量: XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER
    """

    def test_forced_local(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "local")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 1

    def test_forced_single(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "single")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 1

    def test_forced_chinese_local(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "本机")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 1

    def test_forced_fleet(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "fleet")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 2

    def test_forced_multi(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "multi")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 2

    def test_forced_chinese_multi(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "多设备")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 2

    def test_forced_tier_1(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "1")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 1

    def test_forced_tier_2(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", "2")
        svc = _make_svc(tmp_path)
        assert svc._resolve_para_tier({"raw_context": {}}) == 2

    def test_tier_hint_context_2(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"para_tier": "2"}}
        assert svc._resolve_para_tier(req) == 2

    def test_tier_hint_context_fleet(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"tier": "fleet"}}
        assert svc._resolve_para_tier(req) == 2

    def test_tier_hint_context_multi_device(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"para_tier": "multi_device"}}
        assert svc._resolve_para_tier(req) == 2

    def test_tier_hint_context_1(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"para_tier": "1"}}
        assert svc._resolve_para_tier(req) == 1

    def test_escalate_context(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"escalate": True}}
        assert svc._resolve_para_tier(req) == 2

    def test_escalate_context_string_true(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"escalate": "true"}}
        assert svc._resolve_para_tier(req) == 2

    def test_max_devices_gt_1(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"max_devices": 3}}
        assert svc._resolve_para_tier(req) == 2

    def test_max_devices_invalid(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {"max_devices": "not a number"}}
        assert svc._resolve_para_tier(req) == 1

    def test_target_devices_multiple(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {}, "target_devices": ["dev1", "dev2"]}
        assert svc._resolve_para_tier(req) == 2

    def test_target_devices_single(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {}, "target_devices": ["dev1"]}
        assert svc._resolve_para_tier(req) == 1

    def test_target_devices_all(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {}, "target_devices": ["all"]}
        assert svc._resolve_para_tier(req) == 1

    def test_text_marker_multi_device(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {}, "task": "多设备任务"}
        assert svc._resolve_para_tier(req) == 2

    def test_text_marker_all_devices(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {}, "prompt": "调用所有设备"}
        assert svc._resolve_para_tier(req) == 2

    def test_default_tier_1(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_FORCE_TIER", raising=False)
        svc = _make_svc(tmp_path)
        req = {"raw_context": {}, "task": "普通任务"}
        assert svc._resolve_para_tier(req) == 1


# ─────────────── _device_eligible 边界 ───────────────────────────


class TestDeviceEligibleBoundary:
    """_device_eligible 的设备状态检查。

    签名: _device_eligible(self, item: Any) -> bool
    """

    def test_non_dict_returns_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_eligible("not dict") is False

    def test_none_returns_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_eligible(None) is False

    def test_offline_device(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_eligible({"status": "offline"}) is False

    def test_empty_status(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_eligible({"status": ""}) is False

    def test_online_with_matching_tool(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"status": "online", "tools": [{"toolName": "codex", "status": "installed"}]}
        assert svc._device_eligible(device) is True

    def test_online_with_not_installed_tool(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"status": "online", "tools": [{"toolName": "codex", "status": "not_installed"}]}
        assert svc._device_eligible(device) is False

    def test_online_with_running_busy_tool(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {
            "status": "online",
            "tools": [{"toolName": "codex", "status": "running", "currentTask": "task1"}],
        }
        assert svc._device_eligible(device) is False

    def test_online_with_running_no_task(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"status": "online", "tools": [{"toolName": "codex", "status": "running"}]}
        assert svc._device_eligible(device) is True

    def test_online_no_tool_capability_true(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"status": "online", "tools": [], "capabilities": {"codex_cli": True}}
        assert svc._device_eligible(device) is True

    def test_online_no_tool_capability_false(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"status": "online", "tools": [], "capabilities": {"codex_cli": False}}
        assert svc._device_eligible(device) is False

    def test_online_no_tool_no_capability(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"status": "online", "tools": []}
        assert svc._device_eligible(device) is False


# ─────────────── _device_tool 边界 ───────────────────────────────


class TestDeviceToolBoundary:
    """_device_tool 的工具匹配。

    签名: _device_tool(self, device: dict, name: str) -> dict | None
    """

    def test_matching_tool(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"tools": [{"toolName": "codex", "version": "1.0"}]}
        result = svc._device_tool(device, "codex")
        assert result is not None
        assert result["toolName"] == "codex"

    def test_no_matching_tool(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"tools": [{"name": "claude", "version": "1.0"}]}
        assert svc._device_tool(device, "codex") is None

    def test_no_tools_field(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._device_tool({}, "codex") is None

    def test_non_list_tools(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"tools": "codex"}
        assert svc._device_tool(device, "codex") is None

    def test_non_dict_tool_skipped(self, tmp_path):
        svc = _make_svc(tmp_path)
        device = {"tools": ["not dict", {"toolName": "codex"}]}
        result = svc._device_tool(device, "codex")
        assert result is not None
        assert result["toolName"] == "codex"


# ─────────────── _task_subtasks 边界 ─────────────────────────────


class TestTaskSubtasksBoundary:
    """_task_subtasks 的字段兼容性。

    签名: _task_subtasks(self, task: dict) -> list[dict]
    """

    def test_camel_case(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"subTasks": [{"id": "s1"}]}
        assert len(svc._task_subtasks(task)) == 1

    def test_snake_case(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"subtasks": [{"id": "s1"}]}
        assert len(svc._task_subtasks(task)) == 1

    def test_camel_takes_priority(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"subTasks": [{"id": "s1"}], "subtasks": [{"id": "s2"}]}
        # subTasks 优先
        result = svc._task_subtasks(task)
        assert len(result) == 1
        assert result[0]["id"] == "s1"

    def test_none(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._task_subtasks({}) == []
        assert svc._task_subtasks({"subtasks": None}) == []

    def test_non_list(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._task_subtasks({"subtasks": "not a list"}) == []

    def test_filters_non_dict(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"subtasks": [{"id": "s1"}, "not dict", 42, None]}
        result = svc._task_subtasks(task)
        assert len(result) == 1
        assert result[0]["id"] == "s1"


# ─────────────── _dedupe_log_tail 边界 ───────────────────────────


class TestDedupeLogTailBoundary:
    """_dedupe_log_tail 的去重和截断逻辑。

    签名: _dedupe_log_tail(self, logs: list[str], *, max_items=5, max_chars=4000) -> str
    返回 str（非 list）
    """

    def test_removes_duplicates(self, tmp_path):
        svc = _make_svc(tmp_path)
        logs = ["line1", "line2", "line1", "line3", "line2"]
        result = svc._dedupe_log_tail(logs)
        assert isinstance(result, str)
        assert "line3" in result
        assert result.count("line1") <= 1
        assert result.count("line2") <= 1

    def test_max_items_limit(self, tmp_path):
        svc = _make_svc(tmp_path)
        logs = [f"line{i}" for i in range(100)]
        result = svc._dedupe_log_tail(logs)
        assert isinstance(result, str)
        # 只保留最后 5 条
        assert "line99" in result
        assert "line0" not in result

    def test_empty_list(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._dedupe_log_tail([]) == ""

    def test_empty_strings_filtered(self, tmp_path):
        svc = _make_svc(tmp_path)
        result = svc._dedupe_log_tail(["", "  ", "real"])
        assert isinstance(result, str)
        assert "real" in result

    def test_max_chars_limit(self, tmp_path):
        svc = _make_svc(tmp_path)
        logs = ["x" * 2000, "y" * 2000, "z" * 2000]
        result = svc._dedupe_log_tail(logs, max_chars=100)
        assert len(result) <= 100

    def test_custom_max_items(self, tmp_path):
        svc = _make_svc(tmp_path)
        logs = ["a", "b", "c", "d", "e"]
        result = svc._dedupe_log_tail(logs, max_items=2)
        assert "e" in result
        assert "d" in result
        assert "a" not in result


# ─────────────── _is_dispatcher_log ──────────────────────────────


class TestIsDispatcherLogBoundary:
    """_is_dispatcher_log 的日志前缀检测。

    签名: _is_dispatcher_log(self, content: str) -> bool
    前缀: "子任务「", "子任务未派发", "链路不可用", "设备连接已断开", "手动"
    """

    def test_subtask_prefix(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_log("子任务「xxx」已派发") is True

    def test_subtask_not_dispatched_prefix(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_log("子任务未派发：无设备") is True

    def test_link_unavailable_prefix(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_log("链路不可用，请稍后") is True

    def test_device_disconnected_prefix(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_log("设备连接已断开") is True

    def test_manual_prefix(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_log("手动触发任务") is True

    def test_non_dispatcher(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_log("普通日志消息") is False

    def test_empty_string(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_log("") is False


# ─────────────── _is_dispatcher_ack_body ─────────────────────────


class TestIsDispatcherAckBodyBoundary:
    """_is_dispatcher_ack_body 的标记检测。

    签名: _is_dispatcher_ack_body(self, body: str) -> bool
    """

    def test_multi_device_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_ack_body("多设备调度器已派发") is True

    def test_queue_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_ack_body("调用队列已满") is True

    def test_channel_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_ack_body("调度通道开启") is True

    def test_no_device_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_ack_body("未发现在线可用 Codex 设备") is True

    def test_dispatched_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_ack_body("任务已派发到设备") is True

    def test_para_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_ack_body("Para/Codex 已接收") is True

    def test_no_marker(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._is_dispatcher_ack_body("普通回复") is False


# ─────────────── _extract_task_id_from_body ──────────────────────


class TestExtractTaskIdFromBodyBoundary:
    """_extract_task_id_from_body 的正则匹配。

    签名: _extract_task_id_from_body(self, body: str) -> str
    正则: r"任务\\s*ID[:：]\\s*([A-Za-z0-9][A-Za-z0-9._:-]{5,})"
    """

    def test_valid_task_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = "任务 ID：abcdef123456"
        assert svc._extract_task_id_from_body(body) == "abcdef123456"

    def test_full_width_colon(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = "任务 ID：xyz789012345"
        assert svc._extract_task_id_from_body(body) == "xyz789012345"

    def test_half_width_colon(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = "任务 ID:abc123456789"
        assert svc._extract_task_id_from_body(body) == "abc123456789"

    def test_no_match(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._extract_task_id_from_body("no task id here") == ""

    def test_too_short_no_match(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._extract_task_id_from_body("任务 ID：abc") == ""

    def test_empty_body(self, tmp_path):
        svc = _make_svc(tmp_path)
        assert svc._extract_task_id_from_body("") == ""


# ─────────────── _upgrade_legacy_dispatcher_row 边界 ─────────────


class TestUpgradeLegacyDispatcherRowBoundary:
    """_upgrade_legacy_dispatcher_row 的旧消息升级。

    签名: _upgrade_legacy_dispatcher_row(self, row: dict) -> bool
    """

    def test_already_dispatcher_no_change(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": DISPATCHER_MESSAGE_KIND, "role": "system", "body": "x"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_user_role_no_change(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "user", "body": "多设备调度器"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_system_role_no_change(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "system", "body": "多设备调度器"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_no_marker_no_change(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "assistant", "body": "普通回复"}
        assert svc._upgrade_legacy_dispatcher_row(row) is False

    def test_marker_upgrades(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {"kind": "", "role": "assistant", "body": "多设备调度器已派发"}
        assert svc._upgrade_legacy_dispatcher_row(row) is True
        assert row["kind"] == DISPATCHER_MESSAGE_KIND
        assert row["role"] == "system"

    def test_task_id_extracted(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {
            "kind": "",
            "role": "assistant",
            "body": "任务已派发到 Para/Codex 任务 ID：abcdef123456",
        }
        svc._upgrade_legacy_dispatcher_row(row)
        assert row.get("task_id") == "abcdef123456"

    def test_existing_task_id_preserved(self, tmp_path):
        svc = _make_svc(tmp_path)
        row = {
            "kind": "",
            "role": "assistant",
            "body": "多设备调度器 任务 ID：newid1234567",
            "task_id": "existing",
        }
        svc._upgrade_legacy_dispatcher_row(row)
        assert row["task_id"] == "existing"


# ─────────────── _para_task_status_reply 边界 ────────────────────


class TestParaTaskStatusReplyBoundary:
    """_para_task_status_reply 的各类状态分支。

    签名: _para_task_status_reply(self, task: dict) -> str
    """

    def test_completed_status(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._para_task_status_reply({"id": "t1", "status": "completed", "subtasks": []})
        assert "已完成" in body
        assert "t1" in body

    def test_merged_status(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._para_task_status_reply({"id": "t1", "status": "merged", "subtasks": []})
        assert "已完成" in body

    def test_failed_status(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._para_task_status_reply({"id": "t1", "status": "failed", "subtasks": []})
        assert "需要处理" in body

    def test_merge_conflict_status(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._para_task_status_reply({"id": "t1", "status": "merge_conflict", "subtasks": []})
        assert "需要处理" in body

    def test_running_with_subtasks(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {
            "id": "t1",
            "status": "running",
            "subtasks": [
                {"status": "completed", "progress": 100},
                {"status": "running", "progress": 50},
            ],
        }
        body = svc._para_task_status_reply(task)
        assert "运行中" in body
        assert "1/2" in body
        assert "75%" in body

    def test_waiting_without_subtasks(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._para_task_status_reply({"id": "t1", "status": "pending", "subtasks": []})
        assert "已创建" in body or "等待" in body

    def test_no_task_id(self, tmp_path):
        svc = _make_svc(tmp_path)
        body = svc._para_task_status_reply({"status": "completed", "subtasks": []})
        assert "已完成" in body
        assert "任务 ID" not in body

    def test_failed_subtask_triggers_need_handle(self, tmp_path):
        """有 failed 子任务但 task 状态非 failed 时也走"需要处理"分支。"""
        svc = _make_svc(tmp_path)
        task = {
            "id": "t1",
            "status": "running",
            "subtasks": [{"status": "failed", "progress": 0}],
        }
        body = svc._para_task_status_reply(task)
        assert "需要处理" in body


# ─────────────── _result_body 边界 ───────────────────────────────


class TestResultBodyBoundary:
    """_result_body 的各类输入组合。

    签名: _result_body(self, task: dict, subtask: dict) -> str
    """

    def test_with_logs(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"id": "t1", "status": "completed", "title": "my task"}
        subtask = {
            "id": "s1",
            "status": "completed",
            "device_name": "dev1",
            "logs": [{"content": "build ok"}],
        }
        body = svc._result_body(task, subtask)
        assert "dev1" in body or "build ok" in body

    def test_completed_without_logs(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"id": "t1", "status": "completed", "title": "my task"}
        subtask = {"id": "s1", "status": "completed", "device_name": "dev1", "logs": []}
        body = svc._result_body(task, subtask)
        assert "已完成" in body

    def test_failed_with_error(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"id": "t1", "status": "failed", "title": "my task"}
        subtask = {
            "id": "s1",
            "status": "failed",
            "device_name": "dev1",
            "logs": [],
            "last_error": "compile error",
        }
        body = svc._result_body(task, subtask)
        assert "失败" in body
        assert "compile error" in body

    def test_failed_without_error(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"id": "t1", "status": "failed", "title": "my task"}
        subtask = {"id": "s1", "status": "failed", "device_name": "dev1", "logs": []}
        body = svc._result_body(task, subtask)
        assert "失败" in body

    def test_pending_status_returns_empty(self, tmp_path):
        svc = _make_svc(tmp_path)
        task = {"id": "t1", "status": "pending", "title": "my task"}
        subtask = {"id": "s1", "status": "pending", "device_name": "dev1", "logs": []}
        body = svc._result_body(task, subtask)
        assert body == ""

    def test_logs_with_dispatcher_content_filtered(self, tmp_path):
        """dispatcher 日志被过滤后使用剩余 meaningful 日志。"""
        svc = _make_svc(tmp_path)
        task = {"id": "t1", "status": "completed", "title": "task"}
        subtask = {
            "id": "s1",
            "status": "completed",
            "device_name": "dev1",
            "logs": [
                {"content": "子任务「xxx」已派发"},
                {"content": "real output line"},
            ],
        }
        body = svc._result_body(task, subtask)
        assert "real output" in body


# ─────────────── _refresh_dispatcher_row 边界 ────────────────────


class TestRefreshDispatcherRowBoundary:
    """_refresh_dispatcher_row 的边界条件。

    签名: _refresh_dispatcher_row(self, row: dict, task: dict) -> bool
    """

    def test_no_change_when_status_unchanged(self, tmp_path):
        """任务状态未变化时返回 False。"""
        svc = _make_svc(tmp_path)
        row = {
            "task_id": "task1",
            "task_status": "completed",
            "status": "completed",
            "body": "Para 任务已完成，Codex 执行结果已回传。任务 ID：task1",
        }
        task = {"id": "task1", "status": "completed", "subtasks": []}
        changed = svc._refresh_dispatcher_row(row, task)
        assert changed is False

    def test_change_when_status_differs(self, tmp_path):
        """任务状态变化时返回 True 并更新字段。"""
        svc = _make_svc(tmp_path)
        row = {
            "task_id": "task1",
            "task_status": "running",
            "status": "running",
            "body": "old body",
        }
        task = {"id": "task1", "status": "failed", "subtasks": []}
        changed = svc._refresh_dispatcher_row(row, task)
        assert changed is True
        assert row["task_status"] == "failed"
        assert row["status"] == "failed"

    def test_uses_row_task_id_when_task_id_missing(self, tmp_path):
        """task 中无 id 时回退到 row 的 task_id。"""
        svc = _make_svc(tmp_path)
        row = {"task_id": "row-task", "task_status": "", "status": "", "body": ""}
        task = {"status": "completed", "subtasks": []}
        changed = svc._refresh_dispatcher_row(row, task)
        assert changed is True
        assert row["task_id"] == "row-task"

    def test_empty_task_status_keeps_row_status(self, tmp_path):
        """task 中 status 为空时保留 row 原有 status。"""
        svc = _make_svc(tmp_path)
        row = {
            "task_id": "task1",
            "task_status": "running",
            "status": "running",
            "body": "old body",
        }
        task = {"id": "task1", "status": "", "subtasks": []}
        changed = svc._refresh_dispatcher_row(row, task)
        assert changed is True
        assert row["status"] == "running"


# ─────────────── _upsert_result_messages 边界 ────────────────────


class TestUpsertResultMessagesBoundary:
    """_upsert_result_messages 的边界条件。

    签名: _upsert_result_messages(self, *, user_id, dispatch_row, task, rows) -> bool
    """

    def test_skips_non_terminal_subtasks(self, tmp_path):
        """非终态子任务被跳过。"""
        svc = _make_svc(tmp_path)
        dispatch_row = {"task_id": "task1", "dispatch_request_id": "req1"}
        task = {
            "id": "task1",
            "status": "running",
            "subtasks": [
                {"id": "sub1", "status": "running", "device_name": "dev1"},
                {"id": "sub2", "status": "pending", "device_name": "dev2"},
            ],
        }
        rows: list[dict] = []
        changed = svc._upsert_result_messages(
            user_id=1, dispatch_row=dispatch_row, task=task, rows=rows
        )
        assert changed is False
        assert len(rows) == 0

    def test_updates_existing_result_message(self, tmp_path):
        """已存在相同 subtask_id 的结果消息时更新而非新增。"""
        svc = _make_svc(tmp_path)
        existing = {
            "user_id": 1,
            "role": "assistant",
            "kind": "codex_result",
            "task_id": "task1",
            "subtask_id": "sub1",
            "body": "old result",
            "status": "running",
            "task_status": "running",
            "device_name": "",
        }
        dispatch_row = {"task_id": "task1", "dispatch_request_id": "req1"}
        task = {
            "id": "task1",
            "status": "completed",
            "subtasks": [
                {
                    "id": "sub1",
                    "status": "completed",
                    "device_name": "dev1",
                    "logs": [{"content": "done"}],
                    "completed_at": "2025-01-01T00:00:00Z",
                },
            ],
        }
        rows = [existing]
        changed = svc._upsert_result_messages(
            user_id=1, dispatch_row=dispatch_row, task=task, rows=rows
        )
        assert changed is True
        assert len(rows) == 1
        assert rows[0]["status"] == "completed"
        assert rows[0]["device_name"] == "dev1"

    def test_appends_new_result_message(self, tmp_path):
        """无已存在消息时新增。"""
        svc = _make_svc(tmp_path)
        dispatch_row = {"task_id": "task1", "dispatch_request_id": "req1"}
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
        rows: list[dict] = []
        changed = svc._upsert_result_messages(
            user_id=1, dispatch_row=dispatch_row, task=task, rows=rows
        )
        assert changed is True
        assert len(rows) == 1
        assert rows[0]["kind"] == "codex_result"
        assert rows[0]["subtask_id"] == "sub1"

    def test_skips_empty_body_subtask(self, tmp_path):
        """_result_body 返回空时跳过该子任务。"""
        svc = _make_svc(tmp_path)
        dispatch_row = {"task_id": "task1", "dispatch_request_id": "req1"}
        task = {
            "id": "task1",
            "status": "completed",
            "subtasks": [
                {
                    "id": "sub1",
                    "status": "pending",  # pending → _result_body returns ""
                    "device_name": "",
                    "logs": [],
                },
            ],
        }
        rows: list[dict] = []
        changed = svc._upsert_result_messages(
            user_id=1, dispatch_row=dispatch_row, task=task, rows=rows
        )
        assert changed is False
        assert len(rows) == 0
