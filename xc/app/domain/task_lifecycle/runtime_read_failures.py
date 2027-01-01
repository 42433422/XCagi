"""Read-failure classification helpers for runtime results."""

from __future__ import annotations

from typing import Any

from xcagi_core import read_failure_batch, read_failure_summary

from app.domain.task_lifecycle.results import (
    StepOutputs,
    execution_result_outcome_unknown,
    execution_result_pending_state,
)
from app.domain.task_lifecycle.runtime_receipts import (
    receipt_read_complete,
    receipt_state,
    receipt_verified,
)

READ_FAILURE_MESSAGE = "业务数据读取未完成，统计结果不完整。请重新查询。"


def read_failure_message(rows: list[dict[str, Any]]) -> str:
    """Show only allowlisted counts from verified, single-operation overview reads."""
    return read_failure_summary(rows, receipt_verified, StepOutputs, READ_FAILURE_MESSAGE)


def terminal_read_failure(rows: list[dict[str, Any]]) -> bool:
    """Every business call must be a verified read or a matching failed read."""
    return read_failure_batch(rows, receipt_verified, StepOutputs, False)


def _declined_read(row: dict) -> bool:
    """A concrete rejected read is neither permission to retry nor evidence of an answer."""
    receipt = row.get("receipt") or {}
    if not (
        row.get("state") == "blocked" and receipt_state(row) == "blocked"
        and row.get("child_run_id") and row["child_run_id"] == receipt.get("run_id")
        and row.get("child_task_id") and row["child_task_id"] == receipt.get("task_id")
        and (receipt.get("verification") or {}).get("accepted") is False
        and receipt.get("success") is False and receipt.get("verified") is False
        and not any(receipt.get(k) for k in ("pending_approval", "needs_user_input", "reconciliation_required"))
        and not execution_result_outcome_unknown(receipt, include_execution=True)
    ):
        return False
    match receipt.get("tool_calls"):
        case [{"status": "failed", "output": {"success": False, "execution_status": "not_started"} as out} as call]:
            return (bool(call.get("call_id") and call.get("step_id"))
                    and all(row.get(k) == call.get(k) for k in ("tool_id", "action", "params"))
                    and not execution_result_pending_state(out))
    return False


def recovered_read_candidate(rows: list[dict]) -> bool:
    """Review progress after a settled rejection without changing any original status."""
    if read_failure_batch(rows, receipt_verified, StepOutputs, True):
        return True
    if len(rows) < 2 or not all(row.get("read_only") is True for row in rows):
        return False
    if not receipt_read_complete(rows[-1], peers=rows):
        return False
    declined = False
    for row in rows[:-1]:
        if receipt_read_complete(row, peers=rows):
            continue
        if _declined_read(row):
            declined = True
        elif row.get("state") != "failed" or not terminal_read_failure([row]):
            return False
    return declined
