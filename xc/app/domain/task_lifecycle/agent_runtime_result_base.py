"""Base result envelope, output withholding, and interrupted queue projection helpers."""

from __future__ import annotations

import copy
from typing import Any

from xcagi_core import interrupted_queue_receipt

QUEUE_NOTICE = "任务已受理，正在等待后台执行。"


def base_runtime_result(run_id: str) -> dict[str, Any]:
    return {
        "handler": "agent",
        "runtime": "xiaox",
        "run_id": run_id,
        "ok": False,
        "business_completed": False,
        "verified_operations": False,
        "runtime_completed": False,
        "output": "",
        "rounds": 0,
        "tool_calls": [],
        "trajectory": [],
        "session_messages": [],
        "run_events": [],
        "retryable": False,
        "legacy_fallback_allowed": False,
    }


def withhold_runtime_output(
    result: dict[str, Any], *, status: str, error: str, preserve_artifacts: bool = False
) -> None:
    """Keep reviewed evidence, but retract an apparent success rejected by the host."""
    if isinstance(result.get("state_dimensions"), dict):
        result["state_dimensions"]["delivery_status"] = "withheld"
    result.pop("file_sources", None)
    if not preserve_artifacts:
        if files := result.pop("output_artifacts", None):
            result["artifacts"] = [item for item in result.get("artifacts", []) if item not in files]
        kept_output = "本轮结果未通过核验，未发布正文。"
    else:
        kept_output = result.get("output") or error
    result.update(
        ok=False,
        business_completed=False,
        reply_completed=False,
        exit_status=status,
        execution_state=status,
        error=error,
        output=kept_output,
        session_messages=[
            message for message in result.get("session_messages", []) if message["role"] == "user"
        ],
    )


def interrupted_queue_result(run: Any, request_key: str) -> dict[str, Any] | None:
    """Use the committed result only for the interrupted worker that owned this queue turn."""
    receipt: dict[str, Any] | None = interrupted_queue_receipt(run, request_key)
    return copy.deepcopy(receipt)
