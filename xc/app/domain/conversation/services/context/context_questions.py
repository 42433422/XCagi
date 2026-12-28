"""Slot-question and action-description helpers for the context facade."""

from __future__ import annotations

from typing import Any

from xcagi_core import intent_question, intent_slots

from app.domain.conversation.services.context.intent_context import PendingNotifications


class ContextQuestionMixin(PendingNotifications):
    """Present the same required fields the native decision uses."""

    _get_required_slots = staticmethod(intent_slots)
    _get_missing_slots = staticmethod(intent_slots)
    _get_slot_question = staticmethod(intent_question)
    _notify_pending_preserved = PendingNotifications._notify_preserved

    def _build_followup_question(
        self,
        intent: str,
        missing_slots: list[str],
        current_slots: dict[str, Any],
    ) -> str:
        del current_slots
        if not missing_slots:
            return "请提供更多信息"
        priority_order = self._get_required_slots("shipment_generate")
        for slot in priority_order:
            if slot in missing_slots:
                return self._get_slot_question(intent, slot)
        return f"请问{missing_slots[0]}是多少？"

    def _get_action_description(self, intent: str, slots: dict[str, Any]) -> str:
        descriptions = {
            "shipment_generate": f"正在为 {slots.get('unit_name', '该客户')} 生成发货单",
            "products": f"正在查询 {slots.get('keyword', '该产品')} 的产品信息",
            "customers": "正在查询客户信息",
            "shipments": "正在查询发货记录",
            "print_label": "正在处理标签打印",
            "wechat_send": "正在发送微信消息",
        }
        return descriptions.get(intent, f"正在处理 {intent}")
