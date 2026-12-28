"""Project public runtime responses and failures from the host's private execution record."""

from __future__ import annotations

import json
from typing import Any

from xcagi_core import project_runtime

from app.application.agent_runtime.goal_admission import RUNTIME_PRIVATE_KEYS as _PRIVATE_KEYS
from app.domain.office_draft import DRAFT
from app.domain.task_lifecycle.agent_runtime_results import base_runtime_result

_LITE_RUN_METADATA_KEYS = frozenset(
    {
        "task_context",
        "runtime_context",
        "non_retryable",
        "runtime_type",
        "approval_status",
        "execution_status",
        "state_dimensions",
        "task_request_fingerprint",
        "runtime_current_request_key",
        "control_request",
    }
)


def lite_run_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep only status and a short trace for historical rows in a large list poll."""
    return {
        **raw,
        "events": list(raw.get("events") or [])[-6:],
        "steps": [],
        "tool_calls": [],
        "llm_calls": [],
        "retrieval_calls": [],
        "artifacts": [],
        "memory_references": [],
        "final_output": {},
        "metadata": {
            key: value
            for key, value in (raw.get("metadata") or {}).items()
            if key in _LITE_RUN_METADATA_KEYS
        },
    }


def valid_chat_result(result: dict[str, Any]) -> bool:
    """Reject malformed stored results before converting them into user-facing replies."""
    try:
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return False
    return (
        type(result.get("ok")) is bool
        and isinstance(result.get("execution_state"), str)
        and bool(result["execution_state"].strip())
        and isinstance(result.get("output", ""), str)
        and all(
            isinstance(result.get(field, []), list)
            for field in ("business_receipts", "tool_calls", "artifacts", "output_artifacts")
        )
    )


def public_runtime_result(value: Any) -> Any:
    """Project public status, receipts and released text, not drafts or diagnostics."""
    return project_runtime(value, _PRIVATE_KEYS, DRAFT)


def _failure(code: str, message: str, *, run_id: str = "") -> dict[str, Any]:
    result = base_runtime_result(run_id)
    # Admission failures have not entered a runtime; preserve the public shape.
    result.pop("runtime_completed")
    result.update(error_code=code, exit_status=code, error=message)
    return result


def request_persistence_uncertain(result: dict[str, Any]) -> dict[str, Any]:
    message = "原请求收尾尚待核对，请读取原任务回执，不要重新提交业务操作"
    return {
        **{key: value for key, value in result.items() if key != "execution_started"},
        "ok": False,
        "business_completed": False,
        "reply_completed": False,
        "retryable": False,
        "failure_stage": "runtime_persistence",
        "error_code": "runtime_persistence_uncertain",
        "exit_status": "unknown",
        "execution_state": "unknown",
        "reconciliation_required": True,
        "error": message,
        "output": message,
    }
