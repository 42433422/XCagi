"""员工运行时执行指标（进程内计数，供诊断/可观测）。"""

from __future__ import annotations

import os
import threading
from copy import deepcopy
from typing import Any

from xcagi_core import employee_flag

from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.time import utc_now_iso as _now_iso

_lock = threading.Lock()
_DEFAULT_METRICS: dict[str, Any] = {
    "runs_total": 0,
    "runs_success": 0,
    "runs_failed": 0,
    "runs_blocked": 0,
    "runs_pending": 0,
    "triggers_total": 0,
    "orchestrations_total": 0,
    "write_blocks_total": 0,
    "last_run_at": None,
    "by_employee": {},
}
_metrics = deepcopy(_DEFAULT_METRICS)


def _bump(key: str, employee_id: str | None = None, *, delta: int = 1) -> None:
    with _lock:
        _metrics[key] = int(_metrics.get(key) or 0) + delta
        if employee_id:
            row = _metrics["by_employee"].setdefault(employee_id, {})
            row[key] = row.get(key, 0) + delta


def record_employee_run(
    employee_id: str,
    *,
    success: bool,
    blocked: bool = False,
    task: str = "",
    summary: str = "",
    execution_state: str = "",
) -> None:
    from app.domain.task_lifecycle.results import execution_result_pending_state

    pending = execution_result_pending_state({"execution_state": execution_state})
    now = _now_iso()
    _bump("runs_total", employee_id)
    outcome = "pending" if pending else "blocked" if blocked else "success" if success else "failed"
    _bump(f"runs_{outcome}", employee_id)
    with _lock:
        _metrics["last_run_at"] = now
        row = _metrics["by_employee"].setdefault(employee_id, {})
        row["last_run_at"] = now
        row["last_execution"] = {
            "executed_at": now,
            "success": bool(success) and not blocked and not pending,
            "blocked": bool(blocked),
            "execution_state": execution_state
            or ("blocked" if blocked else "completed" if success else "failed"),
        }
    if pending:
        return
    try:
        if employee_flag(os.environ.get("XCAGI_DESKTOP_MODE", "").strip().lower()):
            return
        from app.application.ai_circle_service import record_employee_activity

        record_employee_activity(
            employee_id, success=success, blocked=blocked, task=task, summary=summary,
        )
    except RECOVERABLE_ERRORS:  # metrics must never break employee execution
        pass


def record_employee_trigger(employee_id: str, event_type: str) -> None:
    _bump("triggers_total", employee_id)
    with _lock:
        row = _metrics["by_employee"].setdefault(employee_id, {})
        triggers = row.setdefault("triggers_by_event", {})
        triggers[event_type] = int(triggers.get(event_type) or 0) + 1


def record_orchestration(employee_id: str) -> None:
    _bump("orchestrations_total", employee_id)


def record_write_block(employee_id: str) -> None:
    _bump("write_blocks_total", employee_id)


def get_employee_runtime_metrics() -> dict[str, Any]:
    with _lock:
        return {key: deepcopy(_metrics[key]) for key in _DEFAULT_METRICS}


def reset_employee_runtime_metrics() -> None:
    with _lock:
        _metrics.clear()
        _metrics.update(deepcopy(_DEFAULT_METRICS))


__all__ = [
    "get_employee_runtime_metrics",
    "record_employee_run",
    "record_employee_trigger",
    "record_orchestration",
    "record_write_block",
    "reset_employee_runtime_metrics",
]
