"""Read-failure classification helpers for runtime results."""

from __future__ import annotations

from typing import Any

from xcagi_core import read_failure_batch, read_failure_summary

from app.domain.task_lifecycle.results import StepOutputs
from app.domain.task_lifecycle.runtime_receipts import receipt_verified

READ_FAILURE_MESSAGE = "业务数据读取未完成，统计结果不完整。请重新查询。"


def read_failure_message(rows: list[dict[str, Any]]) -> str:
    """Show only allowlisted counts from verified, single-operation overview reads."""
    return read_failure_summary(rows, receipt_verified, StepOutputs, READ_FAILURE_MESSAGE)


def terminal_read_failure(rows: list[dict[str, Any]]) -> bool:
    """Every business call must be a verified read or a matching failed read."""
    return read_failure_batch(rows, receipt_verified, StepOutputs, False)


def recovered_read_candidate(rows: list[dict]) -> bool:
    """Only settled read failures followed by verified progress may request goal review."""
    return read_failure_batch(rows, receipt_verified, StepOutputs, True)
