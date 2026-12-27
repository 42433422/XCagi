"""Pending conversational tasks, field updates and per-user notifications."""

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from xcagi_core import (
    HIGH_PRIORITY_INTENTS as HIGH_PRIORITY_INTENTS,
)
from xcagi_core import (
    LOW_PRIORITY_INTENTS as LOW_PRIORITY_INTENTS,
)
from xcagi_core import (
    SPECIAL_INTENTS as SPECIAL_INTENTS,
)
from xcagi_core import (
    pending_adoption,
)

from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


class AdoptionReason(Enum):
    """采纳原因枚举"""

    NEW_TASK = "new_task"  # 新任务
    MERGE_SLOTS = "merge_slots"  # 槽位合并（相同意图续接）
    SPECIAL_INTENT_PRESERVED = "special_intent_preserved"  # 特殊意图保留
    INTENT_PRESERVED = "intent_preserved"  # 意图保留
    LOW_PRIORITY_SWITCH = "low_priority_switch"  # 低优先级切换
    SWITCH_REQUESTED = "switch_requested"  # 请求切换


@dataclass
class PendingIntent:
    """
    待确认意图

    扩展字段：
    - created_at: 创建时间，用于超时判断
    - last_updated_at: 最后更新时间
    - turn_count: 续接次数统计
    """

    intent: str
    slots: dict[str, Any]
    missing_slots: list[str]
    created_at: float = field(default_factory=time.time)
    source: str = "unknown"
    last_updated_at: float = field(default_factory=time.time)
    turn_count: int = 1

    def is_expired(self, max_age_seconds: float = 300) -> bool:
        """检查是否过期（5分钟无操作）"""
        return time.time() - self.last_updated_at > max_age_seconds

    def merge_slots(self, new_slots: dict[str, Any]) -> "PendingIntent":
        """
        合并新槽位到 pending

        Returns:
            新的 PendingIntent（turn_count + 1）
        """
        merged = self.slots.copy()
        merged.update(new_slots)

        still_missing = [s for s in self.missing_slots if not merged.get(s)]

        return PendingIntent(
            intent=self.intent,
            slots=merged,
            missing_slots=still_missing,
            created_at=self.created_at,
            source=self.source,
            last_updated_at=time.time(),
            turn_count=self.turn_count + 1,
        )

    def to_dict(self) -> dict[str, Any]:
        """转换为字典"""
        return {
            "intent": self.intent,
            "slots": self.slots,
            "missing_slots": self.missing_slots,
            "created_at": self.created_at,
            "source": self.source,
            "last_updated_at": self.last_updated_at,
            "turn_count": self.turn_count,
            "is_expired": self.is_expired(),
        }


class PendingNotifications:
    """Each context retains its own lazy notifier and injection point."""

    def _get_notifier(self):
        """懒加载获取通知器"""
        if not hasattr(self, "_notifier"):
            try:
                from app.contexts.context_notifier import get_context_notifier

                self._notifier = get_context_notifier()
            except ImportError:
                self._notifier = None
        return self._notifier

    def _notify(self, event: str, user_id: str, value: PendingIntent | str, *extra: str) -> None:
        try:
            notifier = self._get_notifier()
            if not notifier:
                return
            data = value if isinstance(value, str) else value.to_dict()
            try:
                getattr(notifier, f"notify_pending_{event}")(user_id, data, *extra)
            except BOUNDARY_ERRORS as exc:
                logger.warning("[INTENT_CONTEXT] Failed to notify: %s", exc)
        except RECOVERABLE_ERRORS as exc:
            logger.warning("[INTENT_CONTEXT] Failed to notify: %s", exc)

    def _notify_preserved(self, user_id: str, pending: PendingIntent, action: str) -> None:
        if pending:
            self._notify("preserved", user_id, pending, action)


class IntentContext(PendingNotifications):
    """Manage pending tasks by user. Reading an expired task clears it."""

    def __init__(self) -> None:
        self._pending_store: dict[str, PendingIntent] = {}

    def set_pending(self, user_id: str, pending: PendingIntent) -> None:
        """
        设置待确认意图

        Args:
            user_id: 用户ID
            pending: 待确认意图
        """
        logger.info(
            "[INTENT_CONTEXT] Set pending: user=%s, intent=%s, missing=%s, turn_count=%s",
            user_id,
            pending.intent,
            pending.missing_slots,
            pending.turn_count,
        )
        self._store_pending(user_id, pending, "created")

    def get_pending(self, user_id: str) -> PendingIntent | None:
        """
        获取待确认意图

        会自动清理过期的 pending

        Args:
            user_id: 用户ID

        Returns:
            PendingIntent 或 None（如果不存在或已过期）
        """
        pending = self._pending_store.get(user_id)

        if pending is None:
            return None

        if pending.is_expired():
            logger.info(
                "[INTENT_CONTEXT] Pending expired: user=%s, intent=%s", user_id, pending.intent
            )
            self.clear_pending(user_id)
            return None

        return pending

    def clear_pending(self, user_id: str, reason: str = "completed") -> None:
        """清除待确认意图"""
        if user_id in self._pending_store:
            old_pending = self._pending_store[user_id]
            del self._pending_store[user_id]
            logger.info(
                "[INTENT_CONTEXT] Cleared pending: user=%s, intent=%s, turn_count=%s",
                user_id,
                old_pending.intent,
                old_pending.turn_count,
            )
            self._notify_cleared(user_id, reason)

    def has_pending(self, user_id: str) -> bool:
        """检查是否有 pending"""
        return self.get_pending(user_id) is not None

    def merge_slots(self, user_id: str, new_slots: dict[str, Any]) -> PendingIntent | None:
        """
        合并新槽位到 pending

        Args:
            user_id: 用户ID
            new_slots: 新提取的槽位

        Returns:
            更新后的 PendingIntent 或 None
        """
        pending = self.get_pending(user_id)
        if not pending:
            return None

        updated = pending.merge_slots(new_slots)
        self._store_pending(user_id, updated, "updated")
        return updated

    def should_adopt_new_intent(
        self, new_intent: str, pending: PendingIntent | None
    ) -> tuple[bool, AdoptionReason, PendingIntent | None]:
        return pending_adoption(new_intent, pending, AdoptionReason)

    def get_pending_summary(self, user_id: str) -> dict[str, Any]:
        """获取 pending 摘要"""
        pending = self.get_pending(user_id)
        if not pending:
            return {"has_pending": False}

        return {
            "has_pending": True,
            "intent": pending.intent,
            "slots": pending.slots,
            "missing_slots": pending.missing_slots,
            "turn_count": pending.turn_count,
            "age_seconds": time.time() - pending.created_at,
            "is_near_expiry": (time.time() - pending.last_updated_at) > 240,
        }

    def cleanup_expired(self) -> int:
        """清理所有过期的 pending"""
        expired_users = []
        for user_id, pending in self._pending_store.items():
            if pending.is_expired():
                expired_users.append(user_id)

        for user_id in expired_users:
            self.clear_pending(user_id)

        if expired_users:
            logger.info("[INTENT_CONTEXT] Cleaned up %s expired pending", len(expired_users))

        return len(expired_users)

    def get_all_pending_count(self) -> int:
        """获取当前 pending 数量"""
        return len(self._pending_store)

    def _store_pending(self, user_id: str, pending: PendingIntent, event: str) -> None:
        """Store the transition and send its corresponding notification."""
        self._pending_store[user_id] = pending
        self._notify(event, user_id, pending)

    def _notify_cleared(self, user_id: str, reason: str) -> None:
        self._notify("cleared", user_id, reason)


class IntentContextContainer:
    _instance: IntentContext | None = None

    @classmethod
    def get_instance(cls) -> IntentContext:
        if cls._instance is None:
            cls._instance = IntentContext()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        cls._instance = None


def get_intent_context() -> IntentContext:
    """获取 IntentContext 单例（向后兼容）"""
    return IntentContextContainer.get_instance()
