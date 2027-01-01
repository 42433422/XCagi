"""Unanswered-question log kept beside the dataset snapshot.

Mature knowledge bases keep a bounded list of questions that retrieved no
evidence so operators can add the missing documents. Frequent repeats collapse
into one row with a counter instead of growing without bound.
"""

from __future__ import annotations

import builtins
import hashlib
from pathlib import Path
from typing import Any

from filelock import FileLock

from app.application.dataset_rag.models import _utc_now_iso
from app.application.dataset_rag.repository import (
    load_dataset_rows,
    make_dataset_row_room,
    write_dataset_snapshot,
)

_MAX_ROWS_PER_DATASET = 500
_LEGACY_QUERY_LIMIT = 500
_MAX_QUERY_DISPLAY = 2000


class DatasetQueryGapStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = FileLock(path.with_suffix(path.suffix + ".lock"))

    def record(self, *, dataset_id: str, tenant_id: str, query: str) -> bool | None:
        text = " ".join(query.split())
        if not text:
            return False
        # Legacy rows at the old boundary may represent truncated questions.
        # Do not attribute new long questions to those ambiguous historical rows.
        long_query = len(text) >= _LEGACY_QUERY_LIMIT
        key = text.casefold()
        if long_query:
            key = hashlib.sha256(key.encode("utf-8")).hexdigest()
        display = text[:_MAX_QUERY_DISPLAY]
        if len(text) > _MAX_QUERY_DISPLAY:
            display += f"…（后续 {len(text) - _MAX_QUERY_DISPLAY} 字符未展示）"
        now = _utc_now_iso()
        with self._lock:
            payload = load_dataset_rows(self.path)
            rows = payload.setdefault(dataset_id, [])
            for row in rows:
                if (
                    row.get("tenant_id") == tenant_id
                    and (row.get("key_version") == 2) == long_query
                    and str(row.get("key") or "") == key
                ):
                    row["count"] = int(row.get("count") or 1) + 1
                    row["last_at"] = now
                    return self._publish(payload)
            if not make_dataset_row_room(rows, tenant_id, _MAX_ROWS_PER_DATASET):
                return False
            rows.append(
                {
                    "key": key,
                    **({"key_version": 2} if long_query else {}),
                    "query": display,
                    "tenant_id": tenant_id,
                    "count": 1,
                    "created_at": now,
                    "last_at": now,
                }
            )
            return self._publish(payload)

    def _publish(self, payload: dict[str, Any]) -> bool | None:
        # Replace can succeed before parent directory fsync fails. Read back
        # under the same writer lock, never retry the counter increment.
        try:
            write_dataset_snapshot(self.path, payload)
        except OSError:
            if load_dataset_rows(self.path) != payload:
                raise
            # Visible now, but durability is still unconfirmed.
            return None
        return True

    def list(
        self, *, dataset_id: str, tenant_id: str = "", limit: int = 20
    ) -> builtins.list[dict[str, Any]]:
        rows = [
            dict(row)
            for row in load_dataset_rows(self.path).get(dataset_id, [])
            if not tenant_id or row.get("tenant_id") == tenant_id
        ]
        rows.sort(
            key=lambda row: (int(row.get("count") or 0), str(row.get("last_at") or "")),
            reverse=True,
        )
        return rows[: max(1, min(limit, 100))]

    def clear(self, *, dataset_id: str, tenant_id: str = "") -> int:
        with self._lock:
            payload = load_dataset_rows(self.path)
            rows = payload.get(dataset_id, [])
            kept = [row for row in rows if tenant_id and row.get("tenant_id") != tenant_id]
            removed = len(rows) - len(kept)
            if kept:
                payload[dataset_id] = kept
            else:
                payload.pop(dataset_id, None)
            write_dataset_snapshot(self.path, payload)
        return removed


def gap_receipt(result: dict[str, Any], outcome: bool | None) -> None:
    """Aggregate attempts without exposing queries or per-tenant identifiers."""
    status = "recorded" if outcome is True else "rejected" if outcome is False else "unconfirmed"
    counts = result.setdefault("query_gap_receipt", {})
    counts[status] = counts.get(status, 0) + 1
    if outcome is not True:
        result["query_gap_recording_unconfirmed"] = True
