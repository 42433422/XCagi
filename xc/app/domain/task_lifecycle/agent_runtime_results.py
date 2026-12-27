"""Pure completion decisions from durable business and model-usage receipts."""
from __future__ import annotations

import copy
from typing import Any, Literal

from xcagi_core import ACTIVE_STATES, WAITING_STATES, runtime_goal_status, runtime_receipt_status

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
    runtime_budget_stop_reason,
    write_goal_unmet,
)
from app.domain.task_lifecycle.runtime_read_failures import (
    READ_FAILURE_MESSAGE,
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


def classify_runtime_result(
    result: dict[str, Any],
    rows: list[dict[str, Any]],
    metadata: dict[str, Any],
    completion_mode: str,
    runtime_status: str,
) -> ClassifiedRunStatus:
    """Return the parent state using durable receipts, not model wording."""
    result.update(
        ok=False, business_completed=False, verified_operations=False, reply_completed=False
    )
    code = result.get("error_code")
    if code in ("raw_sql_refused", "tool_evidence_missing"):
        messages = None
        if code == "raw_sql_refused":
            status = "blocked"
            error = "当前不开放原始 SQL 执行，已拒绝。"
            output = str(result.get("output") or "当前不开放原始 SQL 执行或删除数据表。")
        else:
            status = "failed"
            error = str(
                result.get("error")
                or "任务要求查询或操作平台业务数据，但未调用任何平台工具，未取得执行回执，结果未发布。"
            )
            output = "未能调用平台工具核实业务数据，本轮不提供推测结果。请重试。"
            messages = [m for m in result.get("session_messages", []) if m.get("role") == "user"]
        result.update(
            runtime_status=runtime_status, runtime_completed=runtime_status == "completed",
            exit_status=status, execution_state=status, error=error, output=output, goal_response="",
        )
        if messages is not None:
            result["session_messages"] = messages
        return status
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
    status = runtime_receipt_status(
        result, rows, runtime_status, model_unsettled(metadata),
        receipt_verified, terminal_read_failure, StepOutputs,
    )
    if status == "business_read_failed":
        result.update(
            exit_status="failed",
            execution_state="failed",
            error_code="business_read_failed",
            error=READ_FAILURE_MESSAGE,
            output=read_failure_message(rows),
            reconciliation_required=False,
        )
        return "failed"
    if status == "partial":
        # Keep the original model request fenced without invalidating settled child effects.
        result.update(
            verified_operations=True, model_reconciliation_required=True,
            execution_state="partial", exit_status="partial", retryable=False,
            runtime_completed=False, reconciliation_required=True,
            failure_kind="model_usage_unknown", failure_stage="model",
            error="模型计量待确认", output="操作已完成，模型回复中断，无需重复提交。",
        )
        return "blocked"
    if status == "unknown":
        notice = "执行或模型计量结果尚未确定，请核对原任务回执"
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
        output = "\n".join(lines)
        result.update(
            exit_status="unknown",
            execution_state="unknown",
            reconciliation_required=True,
            needs_verification=True,
            retryable=False,
            error=notice,
            output=output,
        )
        return "blocked"
    if status == "waiting_user":
        pending, clarification = False, None
        for row, call in zip(rows, result["tool_calls"], strict=True):
            if call["execution_state"] not in WAITING_STATES:
                continue
            receipt = row.get("receipt") or {}
            needs_input = receipt.get("needs_user_input")
            pending = pending or bool(receipt.get("pending_approval", not needs_input))
            if clarification is None and needs_input is True:
                candidate = receipt.get("clarification")
                if isinstance(candidate, dict):
                    clarification = candidate
        result.update(
            exit_status=status, execution_state=status, pending_approval=pending,
            output="业务任务正在等待审批或授权，尚未完成。",
        )
        if clarification is not None:
            question = str(clarification.get("question") or "请补充原任务信息")
            result.update(
                needs_user_input=True,
                clarification=copy.deepcopy(clarification),
                clarification_question=question,
                output=question,
            )
        return "waiting_user"
    if status == "running":
        result.update(
            exit_status="running", execution_state="running", output="业务任务仍在执行，尚未完成。"
        )
        return "running"
    if waiting := metadata.get("waiting_input"):
        question = str(waiting.get("question") or "请补充任务信息")
        result.update(
            exit_status="waiting_user",
            execution_state="waiting_user",
            needs_user_input=True,
            clarification_question=question,
            output=question,
        )
        return "waiting_user"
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
    unavailable_plan = result.pop("plan_unavailable", "")
    status, verified = runtime_goal_status(
        result, rows, result["tool_calls"], runtime_status, coverage,
        reviewed_output, execution_result_proven_not_executed,
    )
    if status == "partial":
        # No-effect receipts alone do not authorize recovery of an unverified goal.
        # Receipt projection separately fences continuation on newly settled children.
        result.update(
            exit_status="partial",
            execution_state="partial",
            reconciliation_required=True,
            retryable=False,
            runtime_status=runtime_status,
            runtime_completed=False,
            error="部分业务写入已确认，后续操作未完成，须核对原任务回执",
            output="部分业务写入已确认，后续操作未完成；请核对原任务回执，勿重复提交。",
        )
        return "blocked"
    if status == "runtime_failure":
        result.update(
            exit_status=runtime_status or "failed",
            execution_state="failed",
            runtime_status=runtime_status,
            runtime_completed=False,
            error=result.get("error") or "本轮运行尚未完成，未确认任务完成",
            output="本轮运行尚未完成，未确认任务完成。",
        )
        return "failed"
    if status == "reply_failure":
        missing = coverage.get("error_code")
        result.update(
            exit_status=missing or "empty_reply", execution_state="failed",
            error=coverage["errors"][0] if missing else "模型轮次没有返回可交付的回复",
            output=coverage["errors"][0] if missing else "本轮未返回可交付的回复。",
            runtime_status=runtime_status, runtime_completed=True,
        )
        if missing:
            result.update(error_code=missing, goal_response="")
        return "failed"
    if status == "attachment_evidence_missing":
        message = coverage["errors"][0]
        withhold_runtime_output(result, status="blocked", error=message)
        result.update(error_code=status, goal_response="", output=message)
        return "blocked"
    if status in {"business_read_failed", "execution_receipt_missing"}:
        message = (read_failure_message(rows) if status == "business_read_failed"
                   else "未取得完整的执行回执，任务未完成。")
        result.update(
            exit_status="failed", execution_state="failed", error=message, output=message,
            error_code=status,
        )
        return "failed"
    if status == "goal_verification_required":
        feedback = str(report.get("feedback") or "原始目标仍需逐项核对。")
        result.update(
            exit_status="goal_verification_required",
            execution_state="blocked",
            error="已执行动作不等于整体目标完成，原任务目标仍需核对",
            output=(
                unavailable_plan
                if unavailable_plan and report.get("error_code") == "plan_delivery_unavailable"
                else INCOMPLETE_GOAL_MESSAGE
            ),
            goal_response=reviewed_output,
            verification_feedback=feedback,
            retryable=report.get("status") in {"needs_work", "unavailable"},
        )
        return "blocked"
    mode = str(coverage["mode"])
    result["goal_response"] = reviewed_output
    if mode == "business" and (runtime_status != "completed" or not reviewed_output.strip()):
        result.update(
            output=f"已收到 {verified} 项成功的执行回执。",
            runtime_error=result.pop("error", ""),
            runtime_error_code=result.pop("error_code", ""),
        )
    result.update(
        ok=True,
        exit_status="completed" if mode == "business" else "reply_completed",
        execution_state="completed",
        business_completed=mode == "business",
        reply_completed=mode == "reply",
        runtime_status=runtime_status,
        runtime_completed=runtime_status == "completed",
    )
    return "completed"
