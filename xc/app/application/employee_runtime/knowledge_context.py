"""Bounded knowledge recall for installed employee packs.

Datasets declared by the trusted manifest are queried through the governed
dataset service with the current actor's scope. When no dataset is bound or
retrieval is unavailable, markdown/text files bundled in the pack provide a
deterministic offline fallback.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from xcagi_core import (
    employee_knowledge_datasets,
    employee_knowledge_prompt,
    employee_pack_sections,
    rank_knowledge,
)
from xcagi_core import (
    employee_knowledge_settings as knowledge_settings,
)

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_MAX_QUERY_CHARS = 4000
_MAX_FILE_BYTES = 300_000
_MAX_FILES = 24
_SUFFIXES = frozenset({".md", ".txt"})
_QUERY_STOPWORDS = frozenset(
    {
        "下列", "各项", "关于", "正确", "错误", "的有", "应当", "属于",
        "会计", "处理", "说法", "表述", "企业", "公司", "可以", "不得", "以及",
        "以下", "其中", "符合", "规定", "要求", "情形", "选项", "题目", "问题",
    }
)


def _dataset_results(
    datasets: list[str], query: str, runtime_context: dict[str, Any] | None, top_k: int
) -> Iterator[tuple[str, dict[str, Any]]]:
    from app.application.agent_runtime.pipeline import recall_knowledge_context

    for dataset_id in datasets:
        yield dataset_id, recall_knowledge_context(
            query=query, dataset_id=dataset_id, top_k=top_k, runtime_context=runtime_context,
        )


def _pack_files(directory: Path, root: Path) -> Iterator[tuple[str, str]]:
    from itertools import islice

    files = (p for p in sorted(directory.rglob("*")) if p.is_file() and p.suffix.lower() in _SUFFIXES)
    for path in islice(files, _MAX_FILES):
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_FILE_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
        yield path.relative_to(root).as_posix(), raw


def _pack_sections(employee_id: str, pack_dir: str) -> list[dict[str, str]]:
    from app.application.employee_runtime.loader import resolve_pack_dir

    root = resolve_pack_dir(employee_id)
    if root is None:
        return []
    relative = Path(pack_dir)
    if relative.is_absolute() or ".." in relative.parts:
        return []
    directory = root / relative
    if not directory.is_dir():
        return []
    return employee_pack_sections(_pack_files(directory, root))


def employee_knowledge_context(
    employee_id: str,
    manifest: dict[str, Any],
    query: str,
    runtime_context: dict[str, Any] | None = None,
) -> str:
    """Return bounded prompt context from bound datasets or bundled knowledge files."""
    text = str(query or "").strip()
    if not text:
        return ""
    settings = knowledge_settings(manifest)
    query = text[:_MAX_QUERY_CHARS]
    if settings["datasets"]:
        try:
            results = _dataset_results(settings["datasets"], query, runtime_context, settings["top_k"])
            if context := employee_knowledge_datasets(results):
                return context
        except RECOVERABLE_ERRORS:
            logger.debug("employee knowledge dataset recall unavailable", exc_info=True)
    sections = _pack_sections(employee_id, settings["pack_dir"])
    ranked = rank_knowledge(query.lower(), _QUERY_STOPWORDS, (row["text"].lower() for row in sections))
    return employee_knowledge_prompt(sections, ranked[:settings["top_k"]])


__all__ = ["employee_knowledge_context", "knowledge_settings"]
