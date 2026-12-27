"""Session-scoped SQL history and governed long-term recall for Conscious."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from xcagi_core import recall_memories, session_memory

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_long_term_recall_provider: Callable[[], Any] | None = None


def set_long_term_recall_provider(provider: Callable[[], Any] | None) -> None:
    global _long_term_recall_provider
    _long_term_recall_provider = provider


@dataclass
class MemoryItem:
    role: str
    content: str
    source: str = "session"
    score: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_message(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass
class WorkingMemorySnapshot:
    items: list[MemoryItem] = field(default_factory=list)
    session_id: str = ""
    user_id: str = ""

    @property
    def is_empty(self) -> bool:
        return not self.items

    def as_messages(self) -> list[dict[str, str]]:
        return [item.as_message() for item in self.items]


class WorkingMemory:
    def __init__(
        self, session_id: str = "", user_id: str = "", enable_long_term: bool = True
    ) -> None:
        self._session_id = session_id
        self._user_id = user_id
        self._enable_long_term = enable_long_term

    def recall(self, query: str = "") -> WorkingMemorySnapshot:
        items = list(self._recall_short_term())
        if self._enable_long_term and query:
            items.extend(self._recall_long_term(query))
        return WorkingMemorySnapshot(items, self._session_id, self._user_id)

    def remember(self, role: str, content: str, *, metadata: dict[str, Any] | None = None) -> None:
        if not self._session_id:
            return
        try:
            from app.domain.shared_services.conversation_service import ConversationService

            ConversationService().save_message(
                self._session_id,
                self._user_id or "neuro",
                role,
                content,
                metadata=json.dumps(metadata or {}, ensure_ascii=False),
            )
        except RECOVERABLE_ERRORS:
            logger.debug(
                "WorkingMemory.remember skipped (session=%s)", self._session_id, exc_info=True
            )

    def _recall_short_term(self) -> list[MemoryItem]:
        sid = self._session_id.strip()
        if not sid or not self._user_id:
            return []
        try:
            from app.domain.shared_services.conversation_service import ConversationService

            rows = ConversationService().get_session_messages(sid, limit=50, user_id=self._user_id)
        except RECOVERABLE_ERRORS:
            logger.debug("short-term recall skipped (session=%s)", sid, exc_info=True)
            return []
        return [MemoryItem(role, text) for role, text in session_memory(rows or [])]

    def _recall_long_term(self, query: str) -> list[MemoryItem]:
        provider = _long_term_recall_provider
        if not self._user_id or provider is None:
            return []
        try:
            result = provider().query(self._user_id, query, top_k=3)
        except RECOVERABLE_ERRORS:
            logger.debug("long-term recall skipped (user=%s)", self._user_id, exc_info=True)
            return []
        hits = result.get("hits") if isinstance(result, dict) else None
        return [
            MemoryItem("system", text, "long_term", score, dict(metadata or {}))
            for text, score, metadata in recall_memories(hits or [])
        ]


# Retain one scoped instance. Return the checked reference even if another
# thread resets the slot or requests a different account before return.
_memory = lru_cache(maxsize=1)(WorkingMemory)


def get_working_memory(
    session_id: str = "", user_id: str = "", enable_long_term: bool = True
) -> WorkingMemory:
    memory = _memory(session_id, user_id, enable_long_term)
    return memory


def reset_working_memory() -> None:
    _memory.cache_clear()
