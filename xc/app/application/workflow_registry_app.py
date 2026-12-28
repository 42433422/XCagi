"""Application seam for route-facing workflow registry operations.

The underlying registry remains patchable for tests and runtime integration,
while HTTP routes depend only on the application layer.
"""

from __future__ import annotations

from typing import Any

from app.domain.workflow_tool_action import _normalize_action


def get_workflow_tool_registry(
    runtime_context: dict[str, Any] | None = None, *, include_aiopen: bool = False
) -> dict[str, Any]:
    from app.services.tools_execution.registry import get_workflow_tool_registry as resolve

    return resolve(runtime_context, include_aiopen=include_aiopen)


__all__ = ["_normalize_action", "get_workflow_tool_registry"]
