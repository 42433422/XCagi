"""Read a registered AI role identity without conflating it with availability."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from xcagi_core import employee_identity_card

from app.application.employee_runtime.workspace_io import (
    workspace_directory,
    workspace_file,
    workspace_names,
)


def load_identity_card(
    workspace: str | Path | None, candidate: Any
) -> tuple[dict[str, Any] | None, str]:
    """Return only the canonical role ID, tenant and execution flags from its card."""
    target = candidate.strip() if type(candidate) is str else ""
    if target in ("", ".", "..") or re.search(r"[/\\:\x00-\x1f\x7f]", target):
        return None, "handoff_unknown_employee"
    if not workspace:
        return None, "handoff_identity_unverified"
    folder = Path(workspace) / "employees"
    try:
        with workspace_directory(workspace, folder) as parent_fd:
            if not any(name.endswith(".json") for name in workspace_names(parent_fd)):
                return None, "handoff_identity_unverified"
            try:
                with workspace_file(parent_fd, f"{target}.json", os.O_RDONLY, "r") as handle:
                    loaded = json.load(handle)
            except FileNotFoundError:
                return None, "handoff_unknown_employee"
    except (OSError, ValueError):
        return None, "handoff_identity_unverified"
    card = employee_identity_card(target, loaded)
    return card, "" if card is not None else "handoff_identity_unverified"
