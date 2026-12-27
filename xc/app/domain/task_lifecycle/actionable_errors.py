"""Unified, secret-safe ActionableError contract for agent runtime surfaces.

Every user-visible failure should tell the user four clear things:
- `error_code`: stable machine-readable code
- `stage`: which lifecycle stage failed (routing/permission/tool/model/verify/budget/runtime)
- `user_reason`: plain, honest Chinese explanation (no raw tracebacks or secrets)
- `next_action`: concrete next step the user or host can take
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from xcagi_core import actionable_policy

ErrorStage = Literal[
    "routing",
    "permission",
    "tool",
    "model",
    "verify",
    "budget",
    "runtime",
]

NextAction = Literal[
    "retry",
    "wait_and_retry",
    "reauth",
    "grant_permission",
    "switch_model",
    "open_task",
    "narrow_request",
    "check_version",
]

DEFAULT_FALLBACK_REASON = "运行未完成，原任务和执行回执已保留，请打开原任务查看详情"


@dataclass(frozen=True, slots=True)
class ActionableError:
    error_code: str
    stage: ErrorStage
    user_reason: str
    next_action: NextAction
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "stage": self.stage,
            "user_reason": self.user_reason,
            "next_action": self.next_action,
            "retryable": self.retryable,
        }


def resolve_actionable_error(
    error_code: str,
    *,
    raw_message: str = "",
    allow_passthrough: bool = False,
    outcome_unknown: bool = False,
    default_stage: ErrorStage = "runtime",
) -> ActionableError:
    """Map a host error code into a structured, user-actionable contract.

    Never echoes arbitrary exception text unless the caller explicitly sets
    `allow_passthrough=True` for host-authored messages (such as `react_*` codes).
    """
    code = str(error_code or "xiaox_runtime_failed").strip() or "xiaox_runtime_failed"
    detail = raw_message.strip()[:240] if allow_passthrough and not outcome_unknown else ""
    stage, reason, action, retryable = actionable_policy(code, outcome_unknown, bool(detail))
    return ActionableError(
        code, stage or default_stage, reason or detail or DEFAULT_FALLBACK_REASON, action, retryable
    )
