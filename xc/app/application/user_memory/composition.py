"""Assemble the default snapshot adapter behind the memory service's store port."""

from __future__ import annotations

import os
from collections.abc import Callable
from functools import wraps
from logging import Logger
from pathlib import Path
from types import ModuleType
from typing import ClassVar, Concatenate, Literal, ParamSpec, Self, TypeVar, cast

from app.application.user_memory.feedback import FeedbackMemory, FeedbackPorts
from app.application.user_memory.patterns import ActionMemory, PatternPorts
from app.application.user_memory.preferences import PreferenceMemory
from app.application.user_memory.protocols import (
    JsonObject,
    MemoryAccess,
    MemoryStore,
    late_callback,
)
from app.domain.user_memory.records import UserMemory
from app.infrastructure.user_memory.persistence import MemoryRepository


def resolve_memory_path(default_dir: str, default_path: str) -> Path:
    """Use the same explicit path and directory precedence for both memory APIs."""
    configured_dir = os.environ.get("XCAGI_USER_MEMORY_DIR")
    memory_dir = Path(configured_dir or default_dir)
    return Path(
        os.environ.get("XCAGI_USER_MEMORY_JSON_PATH")
        or (memory_dir / "memory_store.json" if configured_dir else default_path)
    )


def create_memory_repository(
    *,
    storage_type: str,
    memory_path: Path,
    new_memory: Callable[[str], UserMemory],
    now: Callable[[], str],
    logger: Logger,
    deserialize: Callable[[JsonObject], UserMemory] = UserMemory.from_dict,
) -> MemoryRepository:
    return MemoryRepository(
        storage_type=storage_type,
        memory_path=memory_path,
        backend=None,
        new_memory=new_memory,
        now=now,
        logger=logger,
        deserialize=deserialize,
    )


_P = ParamSpec("_P")
_R = TypeVar("_R")
_C = TypeVar("_C")


def memory_operation(
    component: str, method: Callable[Concatenate[_C, _P], _R], name: str = ""
) -> Callable[Concatenate[MemoryOperations, _P], _R]:
    """Keep each component's signature and resolve the live instance on every call."""

    @wraps(method)
    def call(self: MemoryOperations, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        bound = getattr(getattr(self, component), method.__name__)
        return cast(_R, bound(*args, **kwargs))

    call.__name__ = name or method.__name__
    return call


class MemorySingleton:
    """Cache one instance per public store or service. The two APIs stay isolated."""

    _instance: ClassVar[MemorySingleton | None] = None
    _initialized: bool

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cast(Self, cls._instance)


class MemoryOperations:
    """Both entry points share these operations, never their mutable stores."""

    _store: MemoryStore

    def _bind_memory(
        self, api: ModuleType, corrected_policy: Literal["legacy_penalty", "reassign"]
    ) -> MemoryAccess:
        # Resolve the clock, factories and limits when the operation runs.
        access = MemoryAccess(
            transaction=late_callback(lambda: self._store.transaction),
            get_memory=late_callback(lambda: self._store.get_memory),
            save_memory=late_callback(lambda: self._store.save_memory),
            new_memory=lambda user_id: api.UserMemory(user_id=user_id),
            now=lambda: api.datetime.now().isoformat(),
        )
        self._preferences = PreferenceMemory(
            access, late_callback(lambda: self.get_preference), api.logger
        )
        self._patterns = ActionMemory(
            access,
            PatternPorts(
                action_factory=late_callback(lambda: api.ActionPattern),
                context_factory=late_callback(lambda: api.ContextSummary),
                pattern_key=late_callback(lambda: self._make_pattern_key),
                save_context=late_callback(lambda: self._save_context_summary),
                similarity=late_callback(lambda: self._calculate_similarity),
                native_similarity=lambda: (
                    getattr(self._calculate_similarity, "__func__", None) is _DEFAULT_SIMILARITY
                    and getattr(self._patterns.calculate_similarity, "__func__", None) is _DEFAULT_SLOT_SCORE
                ),
                analyze_sequence=late_callback(lambda: self._analyze_action_sequence),
                max_actions=lambda: api.MAX_FREQUENT_ACTIONS,
                max_contexts=lambda: api.MAX_CONTEXT_SUMMARIES,
            ),
            api.logger,
        )
        self._feedback = FeedbackMemory(
            access,
            FeedbackPorts(
                record_factory=late_callback(lambda: api.FeedbackRecord),
                adjust_weights=late_callback(lambda: self._adjust_pattern_weights),
                max_history=lambda: api.MAX_FEEDBACK_HISTORY,
                corrected_policy=corrected_policy,
            ),
            api.logger,
        )
        return access

    add_preference = memory_operation("_preferences", PreferenceMemory.add_preference)
    get_preference = memory_operation("_preferences", PreferenceMemory.get_preference)
    get_all_preferences = memory_operation("_preferences", PreferenceMemory.get_all_preferences)
    apply_preference_to_slots = memory_operation("_preferences", PreferenceMemory.apply_preference_to_slots)
    record_action = memory_operation("_patterns", ActionMemory.record_action)
    _make_pattern_key = memory_operation("_patterns", ActionMemory.make_pattern_key, "_make_pattern_key")
    _save_context_summary = memory_operation("_patterns", ActionMemory.save_context_summary, "_save_context_summary")
    get_recent_actions = memory_operation("_patterns", ActionMemory.get_recent_actions)
    get_similar_pattern = memory_operation("_patterns", ActionMemory.get_similar_pattern)
    _calculate_similarity = memory_operation("_patterns", ActionMemory.calculate_similarity, "_calculate_similarity")
    _analyze_action_sequence = memory_operation("_patterns", ActionMemory.analyze_action_sequence, "_analyze_action_sequence")
    get_habit_suggestions = memory_operation("_patterns", ActionMemory.get_habit_suggestions)
    add_feedback = memory_operation("_feedback", FeedbackMemory.add_feedback)
    _adjust_pattern_weights = memory_operation("_feedback", FeedbackMemory.adjust_pattern_weights, "_adjust_pattern_weights")
    get_feedback_stats = memory_operation("_feedback", FeedbackMemory.get_feedback_stats)


# A customized service or component still receives each candidate in order.
_DEFAULT_SIMILARITY = MemoryOperations._calculate_similarity
_DEFAULT_SLOT_SCORE = ActionMemory.calculate_similarity
