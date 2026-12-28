"""The conversation routes and chat application share authorization, timeouts and stream markers."""

import pytest

from app.application.ai_chat.compat import helpers as chat_helpers
from app.fastapi_routes.domains.conversation import helpers


@pytest.mark.parametrize(
    "name",
    [
        "_ensure_chat_db_read_authorized",
        "_chat_db_read_grace_seconds_left",
        "_touch_chat_db_read_grace",
        "_chat_db_read_grace_until",
        "_chat_db_read_grace_lock",
        "_xcagi_chat_timeout_error_payload",
        "_xcagi_chat_timeout_seconds",
        "_xcagi_stream_first_token_timeout_seconds",
        "_xcagi_stream_idle_notice_seconds",
    ],
)
def test_timeout_helpers_share_implementation(name):
    assert getattr(helpers, name) is getattr(chat_helpers, name)


class TestXcagiChatTimeoutSeconds:
    def test_default(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_TIMEOUT_SEC", raising=False)
        assert helpers._xcagi_chat_timeout_seconds() == 120.0

    def test_custom(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_TIMEOUT_SEC", "60")
        assert helpers._xcagi_chat_timeout_seconds() == 60.0

    def test_clamped_min(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_TIMEOUT_SEC", "1")
        assert helpers._xcagi_chat_timeout_seconds() == 5.0

    def test_clamped_max(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_TIMEOUT_SEC", "9999")
        assert helpers._xcagi_chat_timeout_seconds() == 600.0

    def test_invalid(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_TIMEOUT_SEC", "abc")
        assert helpers._xcagi_chat_timeout_seconds() == 120.0


class TestXcagiStreamFirstTokenTimeoutSeconds:
    def test_default(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_STREAM_FIRST_TOKEN_TIMEOUT_SEC", raising=False)
        assert helpers._xcagi_stream_first_token_timeout_seconds() == 20.0

    def test_custom(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_STREAM_FIRST_TOKEN_TIMEOUT_SEC", "30")
        assert helpers._xcagi_stream_first_token_timeout_seconds() == 30.0

    def test_invalid(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_STREAM_FIRST_TOKEN_TIMEOUT_SEC", "bad")
        assert helpers._xcagi_stream_first_token_timeout_seconds() == 20.0


class TestXcagiStreamIdleNoticeSeconds:
    def test_default(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_STREAM_IDLE_NOTICE_SEC", raising=False)
        assert helpers._xcagi_stream_idle_notice_seconds() == 12.0

    def test_custom(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_STREAM_IDLE_NOTICE_SEC", "15")
        assert helpers._xcagi_stream_idle_notice_seconds() == 15.0


class TestXcagiChatTimeoutErrorPayload:
    def test_structure(self):
        payload = helpers._xcagi_chat_timeout_error_payload(120.0)
        assert payload["success"] is False
        assert "120" in payload["message"]
        assert payload["execution_outcome"] == "unknown"
        assert payload["requires_reconciliation"] is True
        assert payload["message"] == payload["response"] == payload["data"]["text"]
        assert "勿重复提交" in payload["message"]


class TestStripPlannerStreamMarkers:
    def test_splits_user_text_and_thinking(self):
        from app.application.planner_display_markers import strip_planner_stream_markers

        merged = "你好 [正在调用工具:excel.read] 已读完。"
        user_text, thinking = strip_planner_stream_markers(merged)
        assert "[正在调用工具" not in user_text
        assert "你好" in user_text
        assert "已读完" in user_text
        assert thinking is not None
        assert "正在调用工具:excel.read" in thinking

    def test_empty_merged(self):
        from app.application.planner_display_markers import strip_planner_stream_markers

        user_text, thinking = strip_planner_stream_markers("")
        assert user_text == ""
        assert thinking is None
