"""Adapt paired SQL tool receipts to the native OpenHands 1.64.1 detector."""

from __future__ import annotations

import json
from typing import Any

from xcagi_core import detect_tool_loop


def loop_pattern(history: list[dict[str, Any] | str]) -> str | None:
    """Keep Python equality for unhashable JSON values, including numeric keys."""
    keys, rows = [], []

    def key(value):
        keys.append(value)
        return keys.index(value)

    for item in history:
        if isinstance(item, str):
            continue  # Older ledger entries contain only an opaque digest.
        action = item.get("action") or {}
        name = str(action.get("tool") or "")
        group = str(action.get("group") or action.get("call_id") or "")
        args, error = _json_value(action.get("arguments")), item.get("error")
        outcome = (str(error),) if error else (name, _json_value(item.get("observation")))
        rows.append((key((name, args)), key(outcome), group, args is None, bool(error)))
    return detect_tool_loop(rows)


def _json_value(value: Any) -> Any:
    """Normalise to plain JSON data so equality never depends on object identity."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError):
        return str(value)


def build_observation_record(
    name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
    observation: dict[str, Any],
) -> dict[str, Any]:
    error = (
        str(result.get("error_code") or result.get("error") or result.get("status") or "")
        if result.get("success") is False or str(result.get("status") or "") in {"failed", "error"}
        else ""
    )
    return {
        "action": {
            "tool": name,
            "arguments": {k: v for k, v in arguments.items() if k != "call_id"},
            "call_id": str(arguments.get("call_id") or ""),
            "group": str(result.get("request_group") or arguments.get("call_id") or ""),
        },
        "observation": observation,
        "error": error,
    }


def record_loop_stop(
    run: Any,
    metadata: dict[str, Any],
    history: list[dict[str, Any]],
    extra: dict[str, Any],
    message: str,
) -> None:
    """Persist the readable stop reason once; later observations keep the first one."""
    if metadata.get("tool_call_limit"):
        return
    metadata["tool_call_limit"] = {
        "reason": "tool_loop_detected",
        "used_tool_calls": metadata.get("tool_invocation_count", 0),
        "observations": len(history),
        **extra,
    }
    run.add_event(
        "runtime.tool.stopped",
        message,
        {"reason": "tool_loop_detected", **extra},
    )
