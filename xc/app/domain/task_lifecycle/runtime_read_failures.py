"""Read-failure classification helpers for runtime results."""

from __future__ import annotations

from typing import Any

from xcagi_core import matching_read_failure, read_failure_batch

from app.domain.task_lifecycle.results import StepOutputs
from app.domain.task_lifecycle.runtime_receipts import receipt_verified

READ_FAILURE_MESSAGE = "业务数据读取未完成，统计结果不完整。请重新查询。"


def read_failure_message(rows: list[dict[str, Any]]) -> str:
    """Show only allowlisted counts from verified, single-operation overview reads."""
    facts: dict[str, set[int]] = {}

    def count(label: str, value: Any) -> None:
        if type(value) is int and value >= 0:
            facts.setdefault(label, set()).add(value)

    for row in rows:
        tool = row.get("tool_id")
        if (
            tool not in ("market", "delivery")
            or row.get("action") != "overview"
            or row.get("read_only") is not True
            or not receipt_verified(row)
        ):
            continue
        calls = row["receipt"].get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            continue
        call = calls[0]
        if call.get("tool_id") != tool or call.get("action") != "overview":
            continue
        output = call.get("output")
        if not isinstance(output, dict) or output.get("success") is not True:
            continue
        data = output.get("data")
        if not isinstance(data, dict):
            continue
        if tool == "market":
            counts = data.get("counts")
            if data.get("source") == "market_admin_catalog" and isinstance(counts, dict):
                count("市场商品", counts.get("total"))
                count("在架", counts.get("listed"))
        else:
            standard = data.get("standard")
            if (
                isinstance(standard, dict)
                and standard.get("source") == "standard_delivery_accounts"
            ):
                summary = standard.get("summary")
                if isinstance(summary, dict):
                    count("买断交付", summary.get("purchased_accounts"))
                    count("完成", summary.get("completed"))
                    count("待安装", summary.get("pending_install"))
            count("企业客户", data.get("enterprise_customers"))
    values = [f"{label} {next(iter(nums))}" for label, nums in facts.items() if len(nums) == 1]
    prefix = "已取得的统计：" + "，".join(values) + "。" if values else ""
    dispatch_reasons = {
        "permission": "查询派发时权限不足，请核对当前账号的查询权限。",
        "transient": "查询派发时服务暂时不可用，请稍后再查。",
        "permanent": "查询派发失败，请管理员检查服务配置。",
        "programming": "查询派发时发生程序错误，请联系管理员。",
    }
    for row in reversed(rows):
        receipt = row.get("receipt") or {}
        if (
            row.get("read_only") is True
            and row.get("state") == "failed"
            and receipt.get("error_code") == "worker_execution_failed"
            and receipt.get("failure_stage") == "dispatch"
            and receipt.get("success") is False
            and receipt.get("tool_calls") == []
            and row.get("child_run_id")
            and row.get("child_task_id")
            and matching_read_failure(row, receipt, StepOutputs, False)
            and isinstance(kind := receipt.get("failure_kind"), str)
            and kind in dispatch_reasons
        ):
            return prefix + "有一项查询未启动。" + dispatch_reasons[kind]
    for row in reversed(rows):
        receipt = row.get("receipt") or {}
        message = str(receipt.get("message") or "").strip()
        if (
            row.get("read_only") is True
            and message
            and message != READ_FAILURE_MESSAGE
            and matching_read_failure(row, receipt, StepOutputs, False)
        ):
            if row.get("state") in {"cancelled", "rejected"}:
                message = "操作已取消，未执行。"
            return prefix + message
    return prefix + "其余数据未能读取，请重新查询缺失项。" if values else READ_FAILURE_MESSAGE


def terminal_read_failure(rows: list[dict[str, Any]]) -> bool:
    """Every business call must be a verified read or a matching failed read."""
    return read_failure_batch(rows, receipt_verified, StepOutputs, False)


def recovered_read_candidate(rows: list[dict]) -> bool:
    """Only settled read failures followed by verified progress may request goal review."""
    return read_failure_batch(rows, receipt_verified, StepOutputs, True)
