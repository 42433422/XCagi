"""Cosine score for dense embedding lists used in retrieval and chunking."""

from __future__ import annotations

from collections.abc import Callable

from xcagi_core import cosine_similarity as cosine_similarity


def embedding_fingerprint(embedder: Callable[[str], list[float]] | None) -> str:
    owner = getattr(embedder, "__self__", embedder)
    identity = getattr(owner, "embedding_fingerprint", "")
    return identity if isinstance(identity, str) else ""
