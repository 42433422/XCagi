"""Built-in starter templates exposed without mutating tenant-owned template data."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from xcagi_core import starter_templates

STARTER_TEMPLATES: list[dict[str, Any]] = json.loads(starter_templates())


def merge_starter_templates(
    templates: list[dict[str, Any]] | None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    existing = list(templates or [])
    existing_ids = {str(row.get("id") or "") for row in existing if isinstance(row, dict)}
    requested = str(category or "all").strip().lower()
    from app.infrastructure.templates.template_preferences import hidden_template_ids

    hidden = hidden_template_ids()
    for raw in STARTER_TEMPLATES:
        if raw["id"] in existing_ids:
            continue
        if raw["id"] in hidden:
            continue
        if requested not in {"", "all"} and requested not in {
            str(raw.get("category") or "").lower(),
            str(raw.get("template_type") or "").lower(),
        }:
            continue
        row = deepcopy(raw)
        row.update(
            {
                "source": "builtin_seed",
                "starter": True,
                "read_only": True,
                "is_active": 1,
                "exists": False,
                "file_path": None,
                "preview_capable": True,
                "preview_data": {"columns": row.get("fields") or [], "rows": []},
            }
        )
        existing.append(row)
    return existing
