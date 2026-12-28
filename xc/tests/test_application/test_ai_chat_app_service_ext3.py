"""Tests for app.application.ai_chat_app_service — deep coverage for remaining uncovered branches.

Focus: private methods, error branches, edge cases, and complex conditional logic
not covered by ext/ext2 test suites.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from unittest.mock import Mock, patch

import pytest

from tests.test_application.ai_chat_test_helpers import _make_svc as _make_service


class TestProcessChatDeepErrors:
    def test_empty_message_returns_error(self):
        service = _make_service()
        result = service.process_chat("u1", "")
        assert result["success"] is False
        assert "不能为空" in result["message"]


def _persist_reply(session, response, data, **extra):
    service = _make_service()
    mock_conv = Mock()
    context = {**session, "local_user_id": 17, "actor_id": 17}
    payload = {"success": True, "response": response, "data": data, **extra}
    with patch("app.services.get_conversation_service", return_value=mock_conv):
        service._persist_chat_turn("u1", "hello", context, payload)
    return mock_conv


class TestPersistChatTurnDeep:
    def test_no_session_id_skips(self):
        service = _make_service()
        # Should not raise
        service._persist_chat_turn("u1", "hello", {}, {"success": True})

    def test_with_session_id_persists(self):
        mock_conv = _persist_reply(
            {"session_id": "sess1"}, "world", {"text": "world", "action": "reply", "data": {}}
        )
        assert mock_conv.save_turn.call_count == 1
        assert all(call.kwargs["user_id"] == "17" for call in mock_conv.save_turn.call_args_list)

    def test_with_conversation_id_persists(self):
        mock_conv = _persist_reply({"conversation_id": "conv1"}, "world", {})
        assert mock_conv.save_turn.call_count == 1
        assert all(call.kwargs["user_id"] == "17" for call in mock_conv.save_turn.call_args_list)

    def test_with_tool_call_data(self):
        mock_conv = _persist_reply(
            {"session_id": "sess1"},
            "done",
            {"text": "done", "action": "tool_call", "data": {"tool_key": "products"}},
            toolCall={"tool_id": "products"},
        )
        assert mock_conv.save_turn.call_count == 1
        assert all(call.kwargs["user_id"] == "17" for call in mock_conv.save_turn.call_args_list)


def _inject_excel_context(context, *, hits=None):
    service = _make_service()
    mock_svc = Mock()
    mock_svc.query.return_value = {"success": True, "hits": hits or []}
    with patch("app.application.get_excel_vector_search_app_service", return_value=mock_svc):
        result = service._inject_excel_vector_context("hello", context)
    return mock_svc, result


class TestInjectExcelVectorContextDeep:
    def test_successful_query(self):
        _, result = _inject_excel_context({"excel_index_id": "idx1"}, hits=[{"score": 0.9}])
        assert "excel_vector_context" in result
        assert result["excel_vector_context"]["hits"] == [{"score": 0.9}]

    def test_custom_top_k(self):
        context = {"excel_index_id": "idx1", "excel_top_k": 10, "tenant_id": "tenant-test"}
        mock_svc, _ = _inject_excel_context(context)
        mock_svc.query.assert_called_once_with(
            index_id="idx1", query_text="hello", top_k=10, runtime_context=context
        )

    def test_invalid_top_k_defaults_to_5(self):
        context = {"excel_index_id": "idx1", "excel_top_k": "abc", "tenant_id": "tenant-test"}
        mock_svc, _ = _inject_excel_context(context)
        mock_svc.query.assert_called_once_with(
            index_id="idx1", query_text="hello", top_k=5, runtime_context=context
        )

    def test_vector_index_id_alias(self):
        mock_svc, _ = _inject_excel_context({"excel_vector_index_id": "vidx1"})
        mock_svc.query.assert_called_once()


@contextmanager
def _isolated_chat(*, fixed_settings=True):
    from app.infrastructure.xiaox.policy import RuntimeSettings

    service = _make_service()
    settings = "app.application.agent_runtime.gateway.runtime_settings"
    with (
        patch(settings, return_value=RuntimeSettings()) if fixed_settings else nullcontext(),
        patch.object(service, "_persist_chat_turn"),
        patch.object(service, "_persist_recallable_chat_turn"),
        patch("app.application.ai_chat.dialogue_memory.prepare_chat_turn", return_value=None),
        patch("app.application.ai_chat.dialogue_memory.settle_chat_turn"),
    ):
        yield service


@pytest.mark.parametrize(
    "message",
    [
        "你好",
        "您好",
        "hi",
        "hello",
        "嗨",
        "hi there",
        "查询产品",
        "加入数据库",
        "导入数据库",
        "入库",
        "请导入数据库",
        "A" * 41,
        "生成发货单",
        "查询发货记录",
        "查询甲公司的5003",
        "运行custom_tool",
    ],
)
@pytest.mark.parametrize("source", ["basic", "pro", None])
def test_unqualified_fixed_runtime_never_falls_back_to_local_reply_or_tool(message, source):
    """All source labels and utterances require the same qualified executor."""
    with _isolated_chat() as service:
        result = service.process_chat("unified-failure", message, source=source)
    assert not hasattr(service, "workflow_planner")
    assert result["success"] is False
    assert result["runtime"] == "xiaox"
    assert result["data"]["error_code"] == "runtime_policy_blocked"
    assert result["data"]["business_receipts"] == []
    assert result["data"]["tool_calls"] == []
    assert not result.get("toolCall")
    assert not hasattr(service, "_pending_workflows")


@pytest.mark.parametrize("message", ["", None])
def test_empty_input_stops_before_unified_model(message):
    service = _make_service()
    result = service.process_chat("empty", message)
    assert result == {"success": False, "message": "消息内容不能为空"}
    assert not hasattr(service, "workflow_planner")


def test_unsigned_context_cannot_supply_business_owner():
    from app.application.agent_runtime.gateway import _trusted_context
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

    with pytest.raises(AgentModAuthorizationError, match="登录|身份"):
        _trusted_context({"tenant_id": "999", "local_user_id": 7, "source": "admin"})


@pytest.mark.parametrize(
    "file_context",
    [
        {"file_path": "/test.xlsx", "sheet_name": "Sheet1"},
        {"suggested_use": "unit_products_db", "saved_name": "", "unit_name": "甲"},
        {"suggested_use": "unit_products_db", "saved_name": "f.db", "unit_name": ""},
        {"suggested_use": "unit_products_db", "saved_name": "data.db", "unit_name": "甲公司"},
    ],
)
def test_file_context_reaches_model_without_direct_import(file_context):
    with (
        _isolated_chat() as service,
        patch(
            "app.application.agent_runtime.gateway.run_runtime_task",
            return_value={
                "ok": False,
                "exit_status": "planning_failed",
                "business_completed": False,
            },
        ) as execute,
        patch("app.application.get_unit_products_import_app_service") as direct_import,
    ):
        result = service.process_chat(
            "file-context", "请分析这个文件", source="pro", file_context=file_context
        )
    execute.assert_called_once()
    assert execute.call_args.kwargs["input_data"]["file_context"] == file_context
    assert execute.call_args.kwargs["completion_mode"] == "auto"
    assert execute.call_args.kwargs["completion_mode"] == "auto"
    assert not hasattr(service, "workflow_planner")
    direct_import.assert_not_called()
    assert result["success"] is False
    assert result["business_completed"] is False


@pytest.mark.parametrize(
    "reason",
    ["connection refused", "timed out", "api_key=private-test-secret", "unknown internal error"],
)
def test_runtime_policy_failure_is_safe_and_does_not_call_legacy_chat(reason):
    from app.infrastructure.xiaox.policy import RuntimePolicyError

    with (
        _isolated_chat(fixed_settings=False) as service,
        patch(
            "app.application.agent_runtime.gateway.run_runtime_task",
            side_effect=RuntimePolicyError(reason),
        ),
    ):
        result = service.process_chat("transport-failure", "解释一下库存查询")
    assert not hasattr(service, "workflow_planner")
    assert result["success"] is False
    assert result["data"]["error_code"] == "runtime_not_qualified"
    assert result["data"]["business_receipts"] == []
    assert result["data"]["tool_calls"] == []
    assert "private-test-secret" not in str(result)


@pytest.mark.parametrize("source", ["basic", "pro", "xcagi-pro", "PRO_MODE", "professional"])
def test_all_source_labels_execute_the_same_fixed_runtime(source):
    with (
        _isolated_chat() as service,
        patch(
            "app.application.agent_runtime.gateway.run_runtime_task",
            return_value={
                "ok": True,
                "run_id": "fixed-parent",
                "exit_status": "reply_completed",
                "output": "这是模型生成的说明",
            },
        ) as execute,
    ):
        result = service.process_chat("unified-reply", "解释一下工作方式", source=source)
    execute.assert_called_once()
    assert execute.call_args.kwargs["task"] == "解释一下工作方式"
    assert execute.call_args.kwargs["completion_mode"] == "auto"
    assert execute.call_args.kwargs["completion_mode"] == "auto"
    assert not hasattr(service, "workflow_planner")
    assert result["success"] is True
    assert result["response"] == "这是模型生成的说明"
    assert result["runtime"] == "xiaox"
    assert result["run_id"] == "fixed-parent"
    assert not result.get("toolCall")
