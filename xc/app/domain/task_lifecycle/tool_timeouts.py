"""工具启动和 ELT 单文件阶段预算。"""

from __future__ import annotations

from typing import Any

from xcagi_core import DEFAULT_TOOL_TIMEOUT_SECONDS, tool_budget

PREVIEW_TIMEOUT_SECONDS = 120
EXECUTION_TIMEOUT_SECONDS = 240
ELT_LINKED_PREVIEW_TIMEOUT_SECONDS = 900.0
ELT_FILE_PHASES = {"preview": b"p", "linked_preview": b"l", "execute": b"e"}
# Keep the watchdog five seconds above the actual stage cap for the receipt.
ELT_FILE_WATCHDOG_SECONDS = {
    ELT_FILE_PHASES["preview"]: PREVIEW_TIMEOUT_SECONDS + 5.0,
    ELT_FILE_PHASES["linked_preview"]: ELT_LINKED_PREVIEW_TIMEOUT_SECONDS + 5.0,
    ELT_FILE_PHASES["execute"]: EXECUTION_TIMEOUT_SECONDS + 5.0,
}


def uses_elt_file_deadlines(tool_id: str, action: str, params: dict[str, Any]) -> bool:
    return bool(tool_budget(tool_id, action, params, DEFAULT_TOOL_TIMEOUT_SECONDS)[1])


def tool_timeout_seconds(
    tool_id: str, action: str, params: dict[str, Any] | None, default: float
) -> float:
    return float(tool_budget(tool_id, action, params, default or DEFAULT_TOOL_TIMEOUT_SECONDS)[0])
