"""Pure completion decisions from durable business and model-usage receipts."""
from __future__ import annotations

import copy
from typing import Any, Literal

from xcagi_core import (
    ACTIVE_STATES,
    WAITING_STATES,
    project_runtime_receipts,
    publish_runtime_goal,
    runtime_budget_stop_reason,
)

from app.domain.task_lifecycle.agent_runtime_contract import goal_report_coverage
from app.domain.task_lifecycle.agent_runtime_result_base import (
    base_runtime_result,
    interrupted_queue_result,
    withhold_runtime_output,
)
from app.domain.task_lifecycle.results import (
    StepOutputs,
    execution_result_proven_not_executed,
)
from app.domain.task_lifecycle.runtime_hierarchy_feedback import (
    has_blocking_receipt,
    hierarchy_goal_feedback,
    hierarchy_incomplete_update,
    hierarchy_review_payload,
    revised_reader_calls,
    write_goal_unmet,
)
from app.domain.task_lifecycle.runtime_read_failures import (
    READ_FAILURE_MESSAGE,
    gap_message,
    read_diagnostics,
    read_failure_message,
    terminal_read_failure,
)
from app.domain.task_lifecycle.runtime_receipts import (
    classification_metadata,
    completion_receipt,
    hierarchy_report_verified,
    hierarchy_review_state,
    model_unsettled,
    receipt_read_complete,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
    released_runtime_artifacts,
    runtime_failure_diagnostics,
    verified_receipt_artifacts,
)

__all__ = (
    "ACTIVE_STATES", "ClassifiedRunStatus", "INCOMPLETE_GOAL_MESSAGE", "WAITING_STATES",
    "base_runtime_result", "classification_metadata", "classify_runtime_result", "completion_receipt",
    "failure_diagnostics", "has_blocking_receipt", "hierarchy_goal_feedback",
    "hierarchy_incomplete_update", "hierarchy_report_verified", "hierarchy_review_payload",
    "hierarchy_review_state", "interrupted_queue_result", "model_unsettled", "read_failure_message",
    "receipt_read_complete", "receipt_settled_failure", "receipt_state", "receipt_verified",
    "released_runtime_artifacts", "revised_reader_calls", "runtime_budget_stop_reason",
    "runtime_failure_diagnostics", "terminal_read_failure", "verified_receipt_artifacts",
    "withhold_runtime_output", "write_goal_unmet",
)

INCOMPLETE_GOAL_MESSAGE = (
    "本轮未通过完整性核验，原任务与回执已保留，请核对后重试。整体目标尚未核验完成。"
)
ClassifiedRunStatus = Literal["blocked", "waiting_user", "running", "failed", "completed"]


failure_diagnostics = runtime_failure_diagnostics


def _snapshot(result, rows):
    result["business_receipts"] = copy.deepcopy(rows)
    result["tool_calls"] = [
        {
            "tool": f"{row.get('tool_id', '')}.{row.get('action', '')}",
            "action_id": row.get("call_id"),
            "args": row.get("params") or {},
            "run_id": row.get("child_run_id"),
            "task_id": row.get("child_task_id"),
            "success": (state := receipt_state(row)) == "completed"
            and (row.get("receipt") or {}).get("success") is True,
            "verified": receipt_verified(row, peers=rows),
            "execution_state": state,
        }
        for row in rows
    ]


def _unknown_message(result, rows, notice):
    lines = [notice + "。"]
    verified_reads = [
        row for row in rows if row.get("read_only") is True and receipt_verified(row)
    ]
    if verified_reads:
        labels = list(
            dict.fromkeys(f"{row.get('tool_id')}.{row.get('action')}" for row in verified_reads)
        )
        lines.append(
            f"已核验的只读结果 {len(verified_reads)} 项："
            + "、".join(labels[:8])
            + ("…" if len(labels) > 8 else "")
            + "。写入结果仍需核对。"
        )
    base = str(result.get("output") or "").strip()
    if base and base != notice and "本轮运行尚未完成" not in base:
        lines.append("中断前模型答复（未经回执核对）：\n" + base)
    return "\n".join(lines)


def _read_outcome(status: ClassifiedRunStatus, result: dict, rows: list[dict]) -> ClassifiedRunStatus:
    """Keep settled evidence gaps distinct from user, approval and uncertain-effect waits."""
    if ((status, result.get("error_code")) in {
            ("failed", "business_read_failed"), ("blocked", "react_no_progress_exhausted"),
        }
            and not result.get("reconciliation_required") and not result.get("pending_approval")
            and not result.get("needs_user_input") and (diagnostics := read_diagnostics(rows))):
        message = gap_message(diagnostics)
        result.update(execution_state="blocked", exit_status="blocked", read_evidence=diagnostics,
                      error=message, output=message, retryable=False)
        return "blocked"
    return status


def classify_runtime_result(
    result: dict[str, Any],
    rows: list[dict[str, Any]],
    metadata: dict[str, Any],
    completion_mode: str,
    runtime_status: str,
) -> ClassifiedRunStatus:
    """Return the parent state using durable receipts, not model wording."""
    orig_output = str(result.get("output") or result.get("goal_response") or "")
    orig_user = ""
    for item in reversed(result.get("session_messages") or []):
        if isinstance(item, dict) and item.get("role") == "user":
            orig_user = str(item.get("content") or "")
            break
    status = project_runtime_receipts(
        result, rows, metadata, runtime_status,
        (_snapshot, model_unsettled, receipt_verified, StepOutputs),
        (READ_FAILURE_MESSAGE, read_failure_message, _unknown_message),
    )
    if status is None:
        report = metadata.get("goal_verification")
        if not isinstance(report, dict):
            report = {}
        reviewed_output = str(result.get("goal_response", result.get("output")) or "")
        coverage = goal_report_coverage(
            metadata.get("goal_contract"),
            rows,
            reviewed_output,
            metadata.get("goal_answers"),
            report,
        )
        if not hierarchy_report_verified(metadata, rows, report):
            coverage = {**coverage, "completed": False}
        result["goal_coverage"] = coverage
        status = publish_runtime_goal(
            result, rows, runtime_status, report, reviewed_output,
            (execution_result_proven_not_executed, withhold_runtime_output,
             read_failure_message, INCOMPLETE_GOAL_MESSAGE),
        )
    if status in {"completed", "blocked"} and not rows and not result.get("tool_calls"):
        from app.application.ai_chat.compat.direct_reply_analysis import _ungrounded_reply_claim

        if _ungrounded_reply_claim(orig_user, orig_output):
            withhold_runtime_output(
                result,
                status="failed",
                error="本轮未实际执行任何工具调用，不得编造工具或接口查询结果。",
            )
            result["error_code"] = "ungrounded_tool_claim"
            status = "failed"
    return _read_outcome(status, result, rows)
