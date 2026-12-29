"""Compatibility API assembled from the shared user-memory capabilities.

The legacy six-argument value constructor, JSON path and feedback policy remain
available. JSON writes use the canonical process lock and atomic replacement;
other historical storage values (including ``"sqlite"``) remain process-local.
"""

from __future__ import annotations

import hashlib as hashlib
import json as json
import logging
import os
import sys
from contextlib import AbstractContextManager
from datetime import datetime
from typing import TYPE_CHECKING, Any, Self, cast

from app.application.user_memory.composition import MemoryOperations
from app.domain.user_memory.analysis import analyze_action_sequence as analyze_action_sequence
from app.domain.user_memory.analysis import feedback_stats as feedback_stats
from app.domain.user_memory.analysis import habit_suggestions as habit_suggestions
from app.domain.user_memory.analysis import memory_summary as memory_summary
from app.domain.user_memory.models import ActionPattern as ActionPattern
from app.domain.user_memory.models import ContextSummary as ContextSummary
from app.domain.user_memory.models import FeedbackRecord as FeedbackRecord
from app.domain.user_memory.models import UserMemory as UserMemory
from app.domain.user_memory.records import UserMemory as MemoryRecord
from app.utils.operational_errors import RECOVERABLE_ERRORS as RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.application.user_memory.protocols import MemoryStore

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MEMORY_DIR = os.path.join(BASE_DIR, "user_memory")
JSON_MEMORY_PATH = os.path.join(MEMORY_DIR, "memory_store.json")

MAX_FEEDBACK_HISTORY = 100
MAX_FREQUENT_ACTIONS = 20
MAX_CONTEXT_SUMMARIES = 10


class UserMemoryStore:
    """Preserve the legacy store API while owning one snapshot repository."""

    _instance: UserMemoryStore | None = None
    _initialized: bool

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cast(Self, cls._instance)

    def __init__(self, storage_type: str = "json") -> None:
        if getattr(self, "_initialized", False):
            return
        from app.application.user_memory.composition import (
            create_memory_repository,
            resolve_memory_path,
        )

        self.storage_type = storage_type
        self._cache_dirty: dict[str, bool] = {}
        self._repository = create_memory_repository(
            storage_type=storage_type,
            memory_path=resolve_memory_path(MEMORY_DIR, JSON_MEMORY_PATH),
            new_memory=lambda user_id: UserMemory(user_id=user_id),
            now=lambda: datetime.now().isoformat(),
            logger=logger,
            deserialize=lambda data: UserMemory.from_dict(data),
        )
        self._initialized = True

    @property
    def _memory_cache(self) -> dict[str, MemoryRecord]:
        return self._repository._memory_cache

    @_memory_cache.setter
    def _memory_cache(self, memories: dict[str, MemoryRecord]) -> None:
        self._repository._memory_cache = memories

    def transaction(self) -> AbstractContextManager[None]:
        return self._repository.transaction()

    def _load_all_memories(self) -> None:
        self._repository._load_all_memories()

    def _save_all_memories(self) -> None:
        self._repository._save_all_memories()

    def get_memory(self, user_id: str) -> MemoryRecord | None:
        return self._repository.get_memory(user_id)

    def save_memory(self, user_id: str, memory: MemoryRecord) -> None:
        def persist() -> None:
            if self._should_persist():
                self._save_all_memories()
                self._cache_dirty[user_id] = False

        with self.transaction():
            self._cache_dirty[user_id] = True
            self._repository.save_legacy_memory(user_id, memory, persist)

    def _should_persist(self) -> bool:
        return any(self._cache_dirty.values())


class UserMemoryService(MemoryOperations):
    """Legacy preference, action and feedback API with explicit component ports."""

    _instance: UserMemoryService | None = None
    _initialized: bool
    _store: MemoryStore

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cast(Self, cls._instance)

    def __init__(self, storage_type: str = "json") -> None:
        if getattr(self, "_initialized", False):
            return
        self._store = UserMemoryStore(storage_type=storage_type)
        self._bind_memory(sys.modules[__name__], "legacy_penalty")
        self._initialized = True
        logger.info("用户记忆服务已初始化")

    def get_feedback_stats(self, user_id: str) -> dict[str, Any]:
        return feedback_stats(self._store.get_memory(user_id))

    def get_habit_suggestions(self, user_id: str) -> list[dict[str, Any]]:
        return habit_suggestions(self._store.get_memory(user_id))

    def _analyze_action_sequence(self, memory: MemoryRecord) -> list[dict[str, Any]]:
        return analyze_action_sequence(memory)

    def get_memory_summary(self, user_id: str) -> dict[str, Any]:
        return memory_summary(self._store.get_memory(user_id))


_user_memory_service: UserMemoryService | None = None


def get_user_memory_service() -> UserMemoryService:
    """获取用户记忆服务单例"""
    global _user_memory_service
    if _user_memory_service is None:
        _user_memory_service = UserMemoryService()
    return _user_memory_service


def reset_user_memory_service() -> None:
    """重置用户记忆服务单例"""
    global _user_memory_service
    _user_memory_service = None
    UserMemoryService._instance = None
    UserMemoryStore._instance = None
