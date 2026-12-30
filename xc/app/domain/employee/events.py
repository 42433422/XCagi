"""标准 AI 员工事件类型 + manifest.triggers 键映射。

员工触发（``triggers.on_error`` 等）通过 NeuroBus 订阅这些事件类型实现。
事件类型命名遵循 ``employee.<domain>.<verb>`` 约定，与既有 NeuroBus 事件风格一致。
"""

from __future__ import annotations

from typing import Any

from xcagi_core import employee_flag

EMPLOYEE_EVENT_PREFIX = "employee"

EVENT_TASK_FAILED = "employee.task.failed"
EVENT_QUALITY_FAILED = "employee.quality.failed"
EVENT_COVERAGE_MISSED = "employee.coverage.missed"
EVENT_TASK_COMPLETED = "employee.task.completed"
EVENT_CAMPUS_REPORT_READY = "employee.campus.report.ready"

# manifest.triggers 的布尔键 → 应订阅的事件类型
TRIGGER_KEY_EVENT_MAP: dict[str, str] = {
    "on_error": EVENT_TASK_FAILED,
    "on_quality_fail": EVENT_QUALITY_FAILED,
    "on_coverage_miss": EVENT_COVERAGE_MISSED,
    "on_campus_report_ready": EVENT_CAMPUS_REPORT_READY,
}

ALL_EMPLOYEE_EVENT_TYPES = (
    EVENT_TASK_FAILED,
    EVENT_QUALITY_FAILED,
    EVENT_COVERAGE_MISSED,
    EVENT_TASK_COMPLETED,
    EVENT_CAMPUS_REPORT_READY,
)


def option_name(value: str) -> str:
    """Manifest keywords are ASCII. Preserve Python whitespace and reject malformed surrogates."""
    name = value.strip().lower()
    return name if name.isascii() else "unknown"


def employee_enabled(value: Any) -> bool:
    """Manifest flags accept True and named strings. Numeric 1 does not grant access."""
    return value is True or (isinstance(value, str) and employee_flag(option_name(value)))


def event_types_for_triggers(triggers: dict[str, Any] | None) -> list[str]:
    """根据 manifest.triggers 的布尔开关返回应订阅的事件类型列表。"""
    if not isinstance(triggers, dict):
        return []
    return [event for key, event in TRIGGER_KEY_EVENT_MAP.items() if employee_enabled(triggers.get(key))]


__all__ = [
    "ALL_EMPLOYEE_EVENT_TYPES",
    "EMPLOYEE_EVENT_PREFIX",
    "EVENT_COVERAGE_MISSED",
    "EVENT_QUALITY_FAILED",
    "EVENT_TASK_COMPLETED",
    "EVENT_CAMPUS_REPORT_READY",
    "EVENT_TASK_FAILED",
    "TRIGGER_KEY_EVENT_MAP",
    "event_types_for_triggers",
]
