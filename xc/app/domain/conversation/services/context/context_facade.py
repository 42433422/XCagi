"""Coordinate pending intents with duplicate detection and response history."""

import logging
from typing import Any

from app.domain.conversation.services.context.chat_context import (
    ChatContext,
    ChatTurn,
    get_chat_context,
)
from app.domain.conversation.services.context.context_models import (
    ContextDecision,
    IntentResult,
    ProcessingAction,
    ProcessingResult,
)
from app.domain.conversation.services.context.context_questions import ContextQuestionMixin
from app.domain.conversation.services.context.intent_context import (
    SPECIAL_INTENTS,
    AdoptionReason,
    IntentContext,
    PendingIntent,
    get_intent_context,
)

logger = logging.getLogger(__name__)


class ContextFacade(ContextQuestionMixin):
    def __init__(
        self,
        intent_context: IntentContext | None = None,
        chat_context: ChatContext | None = None,
    ) -> None:
        self._intent_context = (
            intent_context if intent_context is not None else get_intent_context()
        )
        self._chat_context = chat_context if chat_context is not None else get_chat_context()

    @property
    def intent_context(self) -> IntentContext:
        return self._intent_context

    @property
    def chat_context(self) -> ChatContext:
        return self._chat_context

    def process(
        self,
        user_id: str,
        message: str,
        intent_result: IntentResult,
        response_text: str | None = None,
    ) -> ProcessingResult:
        logger.info(
            "[CONTEXT_FACADE] Processing: user=%s, intent=%s, msg=%s...",
            user_id,
            intent_result.primary_intent,
            message[:30],
        )

        is_dup, cached_resp, is_exact = self._chat_context.is_duplicate(
            user_id=user_id,
            message=message,
            intent=intent_result.primary_intent,
            tool_key=intent_result.tool_key,
            slots=intent_result.slots,
        )

        if is_dup and cached_resp:
            response_text = cached_resp
            logger.info("[CONTEXT_FACADE] Duplicate response: user=%s", user_id)
            result = ProcessingResult(
                action=ProcessingAction.DUPLICATE_RESPONSE,
                text=cached_resp,
                data={},
                is_duplicate=True,
                cached_response=cached_resp,
            )
        else:
            result = self._dispatch(user_id, message, intent_result)

        if response_text:
            turn = ChatTurn(
                user_id=user_id,
                message=message,
                intent=intent_result.primary_intent,
                tool_key=intent_result.tool_key,
                slots=intent_result.slots,
                response_text=response_text,
                is_exact_duplicate=result.is_duplicate,
                is_semantic_duplicate=result.is_duplicate and not is_exact,
            )
            self._chat_context.add_turn(user_id, turn)

        return result

    def _dispatch(
        self, user_id: str, message: str, intent_result: IntentResult
    ) -> ProcessingResult:
        decision = self._make_decision(user_id, message, intent_result)

        if decision.action == ProcessingAction.GREETING:
            return self._handle_greeting(user_id, message, decision)
        if decision.action == ProcessingAction.GOODBYE:
            return self._handle_goodbye(user_id, message, decision)
        if decision.action == ProcessingAction.HELP:
            return self._handle_help(user_id, message, decision)
        if decision.action == ProcessingAction.SLOT_FILL:
            return self._handle_slot_fill(user_id, message, intent_result, decision)
        if decision.action == ProcessingAction.TOOL_CALL:
            return self._handle_tool_call(user_id, message, intent_result, decision)
        if decision.action == ProcessingAction.NEGATED:
            return self._handle_negated(user_id, message)
        if decision.action == ProcessingAction.INTENT_SWITCH_QUERY:
            return self._handle_intent_switch_query(user_id, message, intent_result, decision)
        else:
            return ProcessingResult(
                action=ProcessingAction.AI_RESPONSE, text="抱歉，我没有理解您的意思。", data={}
            )

    def _make_decision(
        self, user_id: str, message: str, intent_result: IntentResult
    ) -> ContextDecision:
        pending = self._intent_context.get_pending(user_id)
        primary = intent_result.primary_intent or "unknown"
        if intent_result.is_confirmation and pending:
            return ContextDecision(True, ProcessingAction.TOOL_CALL, "user_confirmed_pending")
        if intent_result.is_negation_intent and pending:
            return ContextDecision(False, ProcessingAction.NEGATED, "user_negated")
        if primary in SPECIAL_INTENTS:
            return ContextDecision(
                True, ProcessingAction(primary), "special_intent", pending_to_preserve=pending
            )
        if not pending:
            return ContextDecision(True, self._action(intent_result), "new_intent")

        adopt, reason, merged = self._intent_context.should_adopt_new_intent(primary, pending)
        if not adopt:
            return ContextDecision(
                True,
                self._action(intent_result, preserve=True),
                f"preserved_{reason.value}",
                pending_to_preserve=pending,
            )
        if reason == AdoptionReason.MERGE_SLOTS:
            slots = merged.slots.copy() if merged else {}
            slots.update(intent_result.slots)
            missing = self._get_missing_slots(primary, slots)
            action = ProcessingAction.SLOT_FILL if missing else ProcessingAction.TOOL_CALL
            return ContextDecision(True, action, "merged_slots", slots, pending)
        if reason == AdoptionReason.SWITCH_REQUESTED:
            return ContextDecision(
                True,
                ProcessingAction.INTENT_SWITCH_QUERY,
                "switch_requested",
                merged.slots if merged else {},
                pending,
            )
        return ContextDecision(
            True, self._action(intent_result), "switched_intent", intent_result.slots
        )

    @staticmethod
    def _action(intent_result: IntentResult, *, preserve: bool = False) -> ProcessingAction:
        if not preserve and not intent_result.primary_intent:
            return ProcessingAction.AI_RESPONSE
        if intent_result.is_greeting:
            return ProcessingAction.GREETING
        if intent_result.is_goodbye:
            return ProcessingAction.GOODBYE
        if intent_result.is_help:
            return ProcessingAction.HELP

        return ProcessingAction.TOOL_CALL

    def _handle_greeting(
        self, user_id: str, message: str, decision: ContextDecision
    ) -> ProcessingResult:
        """处理问候"""
        greeting_texts = [
            "您好！我是 XCAGI 智能助手，很高兴为您服务！",
            "你好呀！有什么可以帮您的吗？",
            "您好！欢迎使用 XCAGI 系统！",
        ]
        base_text = greeting_texts[hash(message) % len(greeting_texts)]

        if decision.pending_to_preserve:
            pending = decision.pending_to_preserve
            text = (
                f"{base_text}\n\n"
                f"（您有一个【{pending.intent}】任务尚未完成，"
                f"还缺少：{', '.join(pending.missing_slots) if pending.missing_slots else '无'}。\n"
                f'请继续补充信息，或说"取消"结束当前任务。）'
            )
            self._notify_pending_preserved(user_id, pending, "greeting")
        else:
            text = base_text

        return ProcessingResult(
            action=ProcessingAction.GREETING,
            text=text,
            data={},
            pending_intent=decision.pending_to_preserve,
        )

    def _handle_goodbye(
        self, user_id: str, message: str, decision: ContextDecision
    ) -> ProcessingResult:
        """处理告别"""
        if decision.pending_to_preserve:
            self._notify_pending_preserved(user_id, decision.pending_to_preserve, "goodbye")
        return ProcessingResult(
            action=ProcessingAction.GOODBYE,
            text="再见！祝您工作顺利！如有需要，随时联系我。",
            data={},
            pending_intent=decision.pending_to_preserve,
        )

    def _handle_help(
        self, user_id: str, message: str, decision: ContextDecision
    ) -> ProcessingResult:
        """处理帮助请求"""
        if decision.pending_to_preserve:
            self._notify_pending_preserved(user_id, decision.pending_to_preserve, "help")
        help_text = """🤖 XCAGI 智能助手功能介绍

📦 发货单管理 - 生成发货单、管理订单
📊 数据查询 - 产品、客户、发货记录
📤 文件处理 - 上传导入、模板分解
💡 智能提醒 - 根据您的操作习惯主动提示

直接说出您的需求，我会智能识别处理。"""

        return ProcessingResult(
            action=ProcessingAction.HELP,
            text=help_text,
            data={},
            pending_intent=decision.pending_to_preserve,
        )

    def _handle_slot_fill(
        self, user_id: str, message: str, intent_result: IntentResult, decision: ContextDecision
    ) -> ProcessingResult:
        """处理槽位填充"""
        intent = intent_result.primary_intent or "unknown"
        slots = decision.merged_slots or intent_result.slots

        pending = PendingIntent(
            intent=intent,
            slots=slots,
            missing_slots=self._get_missing_slots(intent, slots),
            source="context_facade",
        )
        self._intent_context.set_pending(user_id, pending)

        question = self._build_followup_question(intent, pending.missing_slots, slots)

        return ProcessingResult(
            action=ProcessingAction.SLOT_FILL,
            text=question,
            data={"intent": intent, "slots": slots, "missing_slots": pending.missing_slots},
            pending_intent=pending,
        )

    def _handle_tool_call(
        self, user_id: str, message: str, intent_result: IntentResult, decision: ContextDecision
    ) -> ProcessingResult:
        """处理工具调用"""
        intent = intent_result.primary_intent or "unknown"
        slots = decision.merged_slots or intent_result.slots

        self._intent_context.clear_pending(user_id)

        return ProcessingResult(
            action=ProcessingAction.TOOL_CALL,
            text=self._get_action_description(intent, slots),
            data={"intent": intent, "tool_key": intent_result.tool_key or intent, "slots": slots},
        )

    def _handle_negated(self, user_id: str, message: str) -> ProcessingResult:
        """处理否定"""
        self._intent_context.clear_pending(user_id)

        return ProcessingResult(
            action=ProcessingAction.NEGATED, text="好的，已取消。有其他需要帮助的吗？", data={}
        )

    def _handle_intent_switch_query(
        self, user_id: str, message: str, intent_result: IntentResult, decision: ContextDecision
    ) -> ProcessingResult:
        """处理意图切换询问"""
        pending = decision.pending_to_preserve
        new_intent = intent_result.primary_intent or "unknown"
        if pending is None:
            return ProcessingResult(
                action=ProcessingAction.AI_RESPONSE,
                text="抱歉，待续任务已经失效，请重新描述您的需求。",
                data={"new_intent": new_intent, "new_slots": intent_result.slots},
            )

        text = (
            f"您之前有一个【{pending.intent}】任务还没完成。\n"
            f"现在您是想继续完成这个任务，还是切换到【{new_intent}】？\n"
            f'• 说"继续"保留原任务\n'
            f'• 说"切换"开始新任务\n'
            f"• 直接提供信息继续补充"
        )

        return ProcessingResult(
            action=ProcessingAction.INTENT_SWITCH_QUERY,
            text=text,
            data={
                "pending_intent": pending.intent,
                "pending_slots": pending.slots,
                "new_intent": new_intent,
                "new_slots": intent_result.slots,
            },
            pending_intent=pending,
        )

    def update_pending_with_slots(
        self, user_id: str, new_slots: dict[str, Any]
    ) -> PendingIntent | None:
        """更新 pending 的槽位"""
        return self._intent_context.merge_slots(user_id, new_slots)

    def confirm_pending(self, user_id: str) -> PendingIntent | None:
        """确认 pending，准备执行"""
        pending = self._intent_context.get_pending(user_id)
        if pending:
            self._intent_context.clear_pending(user_id)
        return pending

    def cancel_pending(self, user_id: str) -> None:
        """取消 pending"""
        self._intent_context.clear_pending(user_id)

    def get_context_summary(self, user_id: str) -> dict[str, Any]:
        """获取上下文摘要"""
        return {
            "pending": self._intent_context.get_pending_summary(user_id),
            "history": self._chat_context.get_history_summary(user_id),
        }


class ContextFacadeContainer:
    _instance: ContextFacade | None = None

    @classmethod
    def get_instance(cls) -> ContextFacade:
        if cls._instance is None:
            cls._instance = ContextFacade()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        cls._instance = None


def get_context_facade() -> ContextFacade:
    """获取 ContextFacade 单例（向后兼容）"""
    return ContextFacadeContainer.get_instance()
