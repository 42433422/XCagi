"""Derive whole-source coverage only from independently verified read windows."""

from __future__ import annotations

import hashlib
from typing import Any

from xcagi_core import attachment_chunks

MAX_PAGED_TEXT = 2_000_000


def aggregate_attachment_windows(
    windows: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Join one immutable parser projection; gaps or parser uncertainty fail closed."""
    if len(windows) < 2:
        return None
    chunks = attachment_chunks(windows, MAX_PAGED_TEXT)
    if not chunks:
        return None
    source = next(reversed(windows.values()))
    coverage = source["coverage"]
    digest, total = coverage["parsed_sha256"], coverage["parsed_chars"]
    text = "".join(chunks)
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != digest:
        return None
    return {
        "name": source["name"],
        "sha256": source["sha256"],
        "origin": "verified_attachment_segments",
        "text": text,
        "coverage": {
            "status": "complete",
            "parser_status": "complete",
            "parser_partial": False,
            "truncated": False,
            "method": coverage.get("method"),
            "start": 0,
            "end": total,
            "parsed_chars": total,
            "parsed_sha256": digest,
            "next_offset": None,
            "aggregated_from": sorted(windows),
        },
    }
