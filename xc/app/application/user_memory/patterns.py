"""Operation history, pattern retrieval and chronological habit analysis."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from xcagi_core import memory_best_pattern, memory_pattern_key, memory_slot_similarity

from app.application.user_memory.protocols import JsonObject, MemoryAccess, memory_transaction
from app.domain.user_memory.analysis import (
    analyze_action_sequence,
    suggestions_for_sequences,
)
from app.domain.user_memory.analysis import (
    chronological_contexts as chronological_contexts,
)
from app.domain.user_memory.records import ActionPattern, ContextSummary, UserMemory


class ActionFactory(Protocol):
    def __call__(
        self,
        *,
        pattern: str,
        intent: str,
        slots: JsonObject,
        frequency: int,
        last_used: str,
        confidence: float,
    ) -> ActionPattern: ...


class ContextFactory(Protocol):
    def __call__(
        self, *, timestamp: str, intent: str, slots: JsonObject, message: str, turn_count: int
    ) -> ContextSummary: ...


@dataclass(frozen=True)
class PatternPorts:
    action_factory: ActionFactory
    context_factory: ContextFactory
    pattern_key: Callable[[str, JsonObject], str]
    save_context: Callable[[UserMemory, str, JsonObject, str], None]
    similarity: Callable[[JsonObject, JsonObject], float]
    analyze_sequence: Callable[[UserMemory], list[JsonObject]]
    max_actions: Callable[[], int]
    max_contexts: Callable[[], int]
    native_similarity: Callable[[], bool] = lambda: False


class ActionMemory:
    def __init__(self, access: MemoryAccess, ports: PatternPorts, logger: logging.Logger) -> None:
        self.access = access
        self.ports = ports
        self.logger = logger

    @memory_transaction
    def record_action(
        self, user_id: str, intent: str, slots: dict[str, Any], message: str = ""
    ) -> None:
        """记录用户操作模式"""
        memory = self.access.get_memory(user_id)
        if memory is None:
            memory = self.access.new_memory(user_id)
        pattern_key = self.ports.pattern_key(intent, slots)
        existing_pattern = next(
            (a for a in memory.frequent_actions if a.get("pattern") == pattern_key), None
        )
        if existing_pattern:
            existing_pattern["frequency"] += 1
            existing_pattern["last_used"] = self.access.now()
            existing_pattern["confidence"] = min(0.99, existing_pattern["confidence"] + 0.05)
        else:
            new_pattern = self.ports.action_factory(
                pattern=pattern_key,
                intent=intent,
                slots=slots,
                frequency=1,
                last_used=self.access.now(),
                confidence=0.5,
            )
            memory.frequent_actions.insert(0, new_pattern.to_dict())
        memory.frequent_actions.sort(key=lambda x: x.get("frequency", 0), reverse=True)
        memory.frequent_actions = memory.frequent_actions[: self.ports.max_actions()]
        self.ports.save_context(memory, intent, slots, message)
        self.access.save_memory(user_id, memory)
        self.logger.debug("用户 %s 操作已记录: intent=%s, slots=%s", user_id, intent, slots)

    def make_pattern_key(self, intent: str, slots: dict[str, Any]) -> str:
        """生成模式唯一键"""
        return str(memory_pattern_key(intent, slots))

    def save_context_summary(
        self, memory: UserMemory, intent: str, slots: dict[str, Any], message: str
    ) -> None:
        """保存上下文摘要"""
        summary = self.ports.context_factory(
            timestamp=self.access.now(),
            intent=intent,
            slots=slots,
            message=message[:100] if message else "",
            turn_count=1,
        )
        memory.historical_contexts.insert(0, summary.to_dict())
        memory.historical_contexts = memory.historical_contexts[: self.ports.max_contexts()]

    def get_recent_actions(
        self, user_id: str, limit: int = 5, intent_filter: str | None = None
    ) -> list[dict[str, Any]]:
        """获取最近操作模式"""
        memory = self.access.get_memory(user_id)
        if not memory:
            return []
        actions = memory.frequent_actions
        if intent_filter:
            actions = [a for a in actions if a.get("intent") == intent_filter]
        return actions[:limit]

    def get_similar_pattern(
        self, user_id: str, intent: str, slots: dict[str, Any], threshold: float = 0.2
    ) -> dict[str, Any] | None:
        """查找相似的操作模式"""
        memory = self.access.get_memory(user_id)
        if not memory:
            return None
        best: tuple[JsonObject, float] | None = memory_best_pattern(
            memory.frequent_actions, intent, slots, threshold,
            None if self.ports.native_similarity() else self.ports.similarity,
        )
        if best is None:
            return None
        action, score = best
        action["match_score"] = round(score, 3)
        return action

    def calculate_similarity(self, slots1: dict[str, Any], slots2: dict[str, Any]) -> float:
        """计算槽位相似度"""
        return float(memory_slot_similarity(slots1, slots2))

    def get_habit_suggestions(self, user_id: str) -> list[dict[str, Any]]:
        """获取操作习惯建议"""
        memory = self.access.get_memory(user_id)
        if not memory:
            return []
        return suggestions_for_sequences(self.ports.analyze_sequence(memory))

    def analyze_action_sequence(self, memory: UserMemory) -> list[dict[str, Any]]:
        """分析操作序列"""
        return analyze_action_sequence(memory)
