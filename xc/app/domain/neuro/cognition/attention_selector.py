"""Budgeted, chronological selection of the current user's working memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

from xcagi_core import attention_jaccard, attention_terms, select_attention

from app.domain.neuro.cognition.working_memory import MemoryItem, WorkingMemorySnapshot

_tokenize = attention_terms
_jaccard = attention_jaccard


@dataclass
class AttentionResult:
    selected: list[MemoryItem] = field(default_factory=list)
    total_candidates: int = 0
    pruned: int = 0
    estimated_tokens: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.selected

    def as_messages(self) -> list[dict[str, str]]:
        return [item.as_message() for item in self.selected]


class AttentionSelector:
    def __init__(self, token_budget: int = 1500, max_items: int = 6) -> None:
        self._token_budget = token_budget
        self._max_items = max_items

    def select(self, query: str, snapshot: WorkingMemorySnapshot) -> AttentionResult:
        total = len(snapshot.items)
        if not total:
            return AttentionResult()
        selected, used = select_attention(
            query, snapshot.items, self._token_budget, self._max_items
        )
        return AttentionResult(selected, total, total - len(selected), used)


@lru_cache(maxsize=1)
def get_attention_selector() -> AttentionSelector:
    return AttentionSelector()


def reset_attention_selector() -> None:
    get_attention_selector.cache_clear()
