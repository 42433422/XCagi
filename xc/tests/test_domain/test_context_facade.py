"""Comprehensive tests for app.domain.conversation.services.context.context_facade.

Covers: ContextFacade.process, _make_decision, all handler methods,
update_pending_with_slots, confirm_pending, cancel_pending, get_context_summary,
ContextFacadeContainer, and all helper methods.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.domain.conversation.services.context.context_facade import (
    ChatContext,
    ContextDecision,
    ContextFacade,
    ContextFacadeContainer,
    IntentResult,
    ProcessingAction,
    ProcessingResult,
    get_context_facade,
)
from app.domain.conversation.services.context.intent_context import (
    AdoptionReason,
    IntentContext,
    PendingIntent,
)


def _facade(pending=None, *, duplicate=(False, None, False)):
    intents, chat = MagicMock(), MagicMock()
    intents.get_pending.return_value = pending
    chat.is_duplicate.return_value = duplicate
    return ContextFacade(intent_context=intents, chat_context=chat)


def test_real_pending_user_isolation_and_slot_merge():
    facade = ContextFacade(intent_context=IntentContext(), chat_context=ChatContext())
    pending = PendingIntent(
        "shipment_generate", {"unit_name": "Co"}, ["quantity_tins"], turn_count=3
    )
    facade.intent_context.set_pending("A", pending)
    greeting = IntentResult("greeting", None, {}, is_greeting=True)
    assert facade._make_decision("A", "你好", greeting).pending_to_preserve is pending
    other = IntentResult("products", None, {})
    assert facade._make_decision("A", "产品", other).action == ProcessingAction.INTENT_SWITCH_QUERY
    assert facade._make_decision("B", "产品", other).reason == "new_intent"
    values = {"model_number": "M", "tin_spec": "S", "quantity_tins": 0}
    update = IntentResult(pending.intent, None, values)
    decision = facade._make_decision("A", "补充", update)
    assert decision.action == ProcessingAction.SLOT_FILL
    assert decision.merged_slots == {"unit_name": "Co", **values}
    values["quantity_tins"] = 2
    assert facade._make_decision("A", "两桶", update).action == ProcessingAction.TOOL_CALL
    assert pending.slots == {"unit_name": "Co"}


class TestIntentResult:
    def test_defaults(self):
        r = IntentResult(primary_intent=None, tool_key=None, slots={})
        assert r.is_greeting is False
        assert r.is_goodbye is False
        assert r.is_help is False
        assert r.is_confirmation is False
        assert r.is_negation_intent is False
        assert r.is_negated is False
        assert r.confidence == 0.0
        assert r.source == "unknown"


class TestProcessingResult:
    def test_defaults(self):
        r = ProcessingResult(action=ProcessingAction.AI_RESPONSE, text="hi", data={})
        assert r.pending_intent is None
        assert r.is_duplicate is False
        assert r.cached_response is None


class TestProcessDuplicate:
    def test_exact_duplicate_returns_cached(self):
        facade = _facade(duplicate=(True, "cached response", True))

        ir = IntentResult(primary_intent="test", tool_key=None, slots={})
        result = facade.process("user1", "hello", ir)
        assert result.action == ProcessingAction.DUPLICATE_RESPONSE
        assert result.is_duplicate is True
        assert result.cached_response == "cached response"

    def test_semantic_duplicate(self):
        facade = _facade(duplicate=(True, "cached", False))

        ir = IntentResult(primary_intent="test", tool_key=None, slots={})
        result = facade.process("user1", "hello", ir)
        assert result.action == ProcessingAction.DUPLICATE_RESPONSE
        assert result.is_duplicate is True


class TestProcessGreeting:
    def test_greeting_no_pending(self):
        facade = _facade()

        ir = IntentResult(primary_intent="greeting", tool_key=None, slots={}, is_greeting=True)
        result = facade.process("user1", "你好", ir)
        assert result.action == ProcessingAction.GREETING
        # Greeting text is selected from a rotating list via hash(message); some
        # variants contain "XCAGI" and some do not. Assert a stable substring.
        assert result.text  # non-empty greeting

    def test_greeting_with_pending(self):
        pending = PendingIntent(
            intent="shipment_generate", slots={}, missing_slots=["unit_name"], source="test"
        )
        facade = _facade(pending)

        ir = IntentResult(primary_intent="greeting", tool_key=None, slots={}, is_greeting=True)
        with patch.object(facade, "_notify_pending_preserved"):
            result = facade.process("user1", "你好", ir)
        assert result.action == ProcessingAction.GREETING
        assert result.pending_intent is not None


class TestProcessGoodbye:
    def test_goodbye(self):
        facade = _facade()

        ir = IntentResult(primary_intent="goodbye", tool_key=None, slots={}, is_goodbye=True)
        result = facade.process("user1", "再见", ir)
        assert result.action == ProcessingAction.GOODBYE
        assert "再见" in result.text


class TestProcessHelp:
    def test_help(self):
        facade = _facade()

        ir = IntentResult(primary_intent="help", tool_key=None, slots={}, is_help=True)
        result = facade.process("user1", "帮助", ir)
        assert result.action == ProcessingAction.HELP
        assert "XCAGI" in result.text


class TestProcessConfirmation:
    def test_confirmed_pending_triggers_tool_call(self):
        pending = PendingIntent(
            intent="shipment_generate", slots={"unit_name": "Co"}, missing_slots=[], source="test"
        )
        facade = _facade(pending)

        ir = IntentResult(
            primary_intent="shipment_generate", tool_key=None, slots={}, is_confirmation=True
        )
        result = facade.process("user1", "确认", ir)
        assert result.action == ProcessingAction.TOOL_CALL


class TestProcessNegation:
    def test_negated_with_pending(self):
        pending = PendingIntent(
            intent="shipment_generate", slots={}, missing_slots=["unit_name"], source="test"
        )
        facade = _facade(pending)

        ir = IntentResult(
            primary_intent="negation", tool_key=None, slots={}, is_negation_intent=True
        )
        result = facade.process("user1", "取消", ir)
        assert result.action == ProcessingAction.NEGATED
        assert "取消" in result.text


class TestProcessSlotFill:
    def test_missing_slots_triggers_slot_fill(self):
        facade = _facade()

        ir = IntentResult(
            primary_intent="shipment_generate",
            tool_key=None,
            slots={"unit_name": "Co"},
        )
        # The merged intent still has missing slots
        merged_pending = PendingIntent(
            intent="shipment_generate",
            slots={"unit_name": "Co"},
            missing_slots=["model_number", "tin_spec", "quantity_tins"],
            source="test",
        )
        facade.intent_context.should_adopt_new_intent.return_value = (
            True,
            AdoptionReason.MERGE_SLOTS,
            merged_pending,
        )
        # merged_slots in decision must reflect the incomplete state
        decision = ContextDecision(
            should_continue=True,
            action=ProcessingAction.SLOT_FILL,
            reason="merged_slots",
            merged_slots={"unit_name": "Co"},  # missing model_number, tin_spec, quantity_tins
            pending_to_preserve=merged_pending,
        )
        with patch.object(facade, "_make_decision", return_value=decision):
            result = facade.process("user1", "发货给Co", ir)
        assert result.action == ProcessingAction.SLOT_FILL


class TestProcessToolCall:
    def test_all_slots_filled(self):
        facade = _facade()

        ir = IntentResult(
            primary_intent="shipment_generate",
            tool_key="shipment_generate",
            slots={
                "unit_name": "Co",
                "model_number": "M1",
                "tin_spec": "S1",
                "quantity_tins": "10",
            },
        )
        result = facade.process("user1", "发货", ir)
        assert result.action == ProcessingAction.TOOL_CALL
        assert "发货单" in result.text

    def test_no_intent_falls_to_ai_response(self):
        facade = _facade()

        ir = IntentResult(primary_intent=None, tool_key=None, slots={})
        result = facade.process("user1", "随机消息", ir)
        assert result.action == ProcessingAction.AI_RESPONSE


class TestProcessIntentSwitch:
    def test_switch_requested(self):
        pending = PendingIntent(
            intent="shipment_generate", slots={}, missing_slots=["unit_name"], source="test"
        )
        facade = _facade(pending)
        facade.intent_context.should_adopt_new_intent.return_value = (
            True,
            AdoptionReason.SWITCH_REQUESTED,
            pending,
        )

        ir = IntentResult(primary_intent="product_query", tool_key=None, slots={"keyword": "test"})
        result = facade.process("user1", "查产品", ir)
        assert result.action == ProcessingAction.INTENT_SWITCH_QUERY
        assert "切换" in result.text


class TestProcessPreservedIntent:
    def test_preserved_intent_greeting(self):
        pending = PendingIntent(
            intent="shipment_generate", slots={}, missing_slots=["unit_name"], source="test"
        )
        facade = _facade(pending)
        facade.intent_context.should_adopt_new_intent.return_value = (
            False,
            AdoptionReason.INTENT_PRESERVED,
            None,
        )

        ir = IntentResult(primary_intent="greeting", tool_key=None, slots={}, is_greeting=True)
        with patch.object(facade, "_notify_pending_preserved"):
            result = facade.process("user1", "你好", ir)
        assert result.action == ProcessingAction.GREETING

    def test_preserved_intent_tool_call(self):
        pending = PendingIntent(
            intent="shipment_generate", slots={"unit_name": "Co"}, missing_slots=[], source="test"
        )
        facade = _facade(pending)
        facade.intent_context.should_adopt_new_intent.return_value = (
            False,
            AdoptionReason.INTENT_PRESERVED,
            None,
        )

        ir = IntentResult(primary_intent="some_intent", tool_key=None, slots={})
        result = facade.process("user1", "补充信息", ir)
        assert result.action == ProcessingAction.TOOL_CALL


class TestUpdatePendingWithSlots:
    def test_merges_slots(self):
        facade = _facade()
        facade.intent_context.merge_slots.return_value = PendingIntent(
            intent="test", slots={"a": "1"}, missing_slots=[], source="test"
        )

        result = facade.update_pending_with_slots("user1", {"a": "1"})
        assert result is not None
        facade.intent_context.merge_slots.assert_called_once_with("user1", {"a": "1"})


class TestConfirmPending:
    def test_confirms(self):
        pending = PendingIntent(intent="test", slots={}, missing_slots=[], source="test")
        facade = _facade(pending)

        result = facade.confirm_pending("user1")
        assert result is not None
        facade.intent_context.clear_pending.assert_called_once_with("user1")

    def test_no_pending(self):
        facade = _facade()

        result = facade.confirm_pending("user1")
        assert result is None


class TestCancelPending:
    def test_cancels(self):
        facade = _facade()
        facade.cancel_pending("user1")
        facade.intent_context.clear_pending.assert_called_once_with("user1")


class TestGetContextSummary:
    def test_returns_summary(self):
        facade = _facade()
        facade.intent_context.get_pending_summary.return_value = {"intent": "test"}
        facade.chat_context.get_history_summary.return_value = {"turns": 5}

        result = facade.get_context_summary("user1")
        assert "pending" in result
        assert "history" in result


class TestGetRequiredSlots:
    def test_known_intent(self):
        facade = _facade()
        slots = facade._get_required_slots("shipment_generate")
        assert "unit_name" in slots

    def test_unknown_intent(self):
        facade = _facade()
        slots = facade._get_required_slots("unknown_intent")
        assert slots == []


class TestBuildFollowupQuestion:
    def test_no_missing_slots(self):
        facade = _facade()
        q = facade._build_followup_question("test", [], {})
        assert "更多信息" in q

    def test_priority_slot(self):
        facade = _facade()
        q = facade._build_followup_question("shipment_generate", ["unit_name"], {})
        assert "客户" in q

    def test_non_priority_slot(self):
        facade = _facade()
        q = facade._build_followup_question("product_query", ["keyword"], {})
        assert "keyword" in q


class TestGetActionDescription:
    def test_known_intent(self):
        facade = _facade()
        desc = facade._get_action_description("shipment_generate", {"unit_name": "Co"})
        assert "Co" in desc

    def test_unknown_intent(self):
        facade = _facade()
        desc = facade._get_action_description("unknown", {})
        assert "unknown" in desc


class TestNotifyPendingPreserved:
    def test_no_notifier(self):
        facade = _facade()
        facade._notifier = None
        pending = PendingIntent(intent="test", slots={}, missing_slots=[], source="test")
        # Should not raise
        facade._notify_pending_preserved("user1", pending, "greeting")

    def test_with_notifier(self):
        mock_notifier = MagicMock()
        facade = _facade()
        facade._notifier = mock_notifier
        pending = PendingIntent(intent="test", slots={}, missing_slots=[], source="test")
        facade._notify_pending_preserved("user1", pending, "greeting")
        mock_notifier.notify_pending_preserved.assert_called_once()

    def test_notifier_error(self):
        mock_notifier = MagicMock()
        mock_notifier.notify_pending_preserved.side_effect = RuntimeError("fail")
        facade = _facade()
        facade._notifier = mock_notifier
        pending = PendingIntent(intent="test", slots={}, missing_slots=[], source="test")
        # Should not raise
        facade._notify_pending_preserved("user1", pending, "greeting")


class TestContextFacadeContainer:
    def test_get_instance_creates(self):
        ContextFacadeContainer.reset()
        instance = ContextFacadeContainer.get_instance()
        assert isinstance(instance, ContextFacade)

    def test_get_instance_singleton(self):
        ContextFacadeContainer.reset()
        a = ContextFacadeContainer.get_instance()
        b = ContextFacadeContainer.get_instance()
        assert a is b

    def test_reset(self):
        ContextFacadeContainer.reset()
        a = ContextFacadeContainer.get_instance()
        ContextFacadeContainer.reset()
        b = ContextFacadeContainer.get_instance()
        assert a is not b


class TestGetContextFacade:
    def test_returns_facade(self):
        ContextFacadeContainer.reset()
        facade = get_context_facade()
        assert isinstance(facade, ContextFacade)


class TestProcessWithResponseText:
    def test_response_text_cached(self):
        facade = _facade()

        ir = IntentResult(primary_intent="help", tool_key=None, slots={}, is_help=True)
        result = facade.process("user1", "帮助", ir, response_text="AI response")
        facade.chat_context.add_turn.assert_called_once()
