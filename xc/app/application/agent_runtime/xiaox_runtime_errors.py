"""Pure boundary error translation for Xiaox runtime exits.

Extracted from `xiaox_runtime.py` so error classification, user-actionable
messaging, and status transitions can be unit-tested without booting a runtime.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from app.domain.task_lifecycle.actionable_errors import (
    ActionableError,
    resolve_actionable_error,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.transport import XiaoxTransportError


@dataclass(frozen=True, slots=True)
class BoundaryErrorTranslation:
    actionable: ActionableError
    runtime_status: str
    transport_outcome_unknown: bool
    native_event_error: str | None = None
    reconciliation_required: bool = False

    def result_updates(self) -> dict[str, Any]:
        updates: dict[str, Any] = {
            "error_code": self.actionable.error_code,
            "error": self.actionable.user_reason,
            "error_stage": self.actionable.stage,
            "next_action": self.actionable.next_action,
            "retryable": self.actionable.retryable,
            "actionable_error": self.actionable.to_dict(),
        }
        if self.native_event_error is not None:
            updates["native_event_error"] = self.native_event_error
        return updates


def translate_runtime_boundary_error(
    exc: BaseException,
    *,
    logger: logging.Logger | None = None,
) -> BoundaryErrorTranslation:
    """Translate a runtime boundary exception without leaking internal secrets or tracebacks."""
    if isinstance(exc, ImportError):
        if logger is not None:
            logger.error("Xiaox component import failed: %s", exc.name or type(exc).__name__)
        actionable = resolve_actionable_error("runtime_component_unavailable")
        return BoundaryErrorTranslation(
            actionable=actionable,
            runtime_status="failed",
            transport_outcome_unknown=False,
        )

    transport_unknown = False
    if isinstance(exc, XiaoxTransportError):
        transport_unknown = bool(exc.outcome_unknown)

    raw_code = getattr(
        exc,
        "code",
        "xiaox_timeout" if isinstance(exc, TimeoutError) else "xiaox_runtime_failed",
    )
    code = str(raw_code or "xiaox_runtime_failed")
    allow_passthrough = isinstance(exc, XiaoxBindingError) and code.startswith("react_")
    native_event_error: str | None = None
    if isinstance(exc, XiaoxBindingError) and code == "runtime_event_conflict":
        native_event_error = str(exc)
        if logger is not None:
            logger.warning("Xiaox native event rejected: %s", exc)

    actionable = resolve_actionable_error(
        code,
        raw_message=str(exc) if allow_passthrough else "",
        allow_passthrough=allow_passthrough,
        outcome_unknown=transport_unknown,
    )
    runtime_status = "interrupted" if isinstance(exc, TimeoutError) else "failed"
    if isinstance(exc, XiaoxBindingError) and code in {"cancelled", "paused"}:
        runtime_status = code

    return BoundaryErrorTranslation(
        actionable=actionable,
        runtime_status=runtime_status,
        transport_outcome_unknown=transport_unknown,
        native_event_error=native_event_error,
        reconciliation_required=transport_unknown or code == "reconciliation_required",
    )


def checkpoint_runtime_outcome(metadata, result, rows, *, boundary_code=""):
    """Keep the first fault independent of the terminal reconciliation decision."""
    fault = metadata.get("first_failure")
    if not fault and not result.get("ok"):
        kind = boundary_code or result.get("native_failure_code") or result.get("failure_kind")
        if kind and kind not in ("cancelled", "paused"):
            stage = result.get("failure_stage") or "runtime"
            if result.get("error_code") == "goal_verification_interrupted":
                stage = "goal_verification"
            elif kind.startswith("model_"):
                stage = "model"
            elif boundary_code or kind.startswith(("runtime_event_", "xiaox_")):
                stage = "native_event" if kind.startswith(("runtime_event_", "xiaox_")) else "runtime"
            fault = metadata.setdefault("first_failure", {"stage": stage, "kind": kind})
    if fault:
        result["first_failure"] = dict(fault)
    # References are for resumption, not proof. Publication re-reads the bound children.
    calls = {c["action_id"]: c for c in result.get("tool_calls", ()) if c.get("action_id")}
    result["recovery_progress"] = {
        "verified_call_ids": [key for key, call in calls.items() if call.get("verified") is True],
        "uncertain_write_ids": [
            r["call_id"] for r in rows if r.get("call_id") and r.get("read_only") is not True
            and calls.get(r["call_id"], {}).get("execution_state") == "unknown"
        ],
        "verification_state": result.get("verification_state") or "pending",
    }
