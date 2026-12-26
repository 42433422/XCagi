"""Canonical task states. Business code must transition through these rules."""

from __future__ import annotations

from typing import Literal, get_args

from xcagi_core import TASK_TERMINAL, task_backoff, task_transition

TaskState = Literal[
    "created",
    "queued",
    "running",
    "waiting_approval",
    "waiting_input",
    "waiting_auth",
    "paused",
    "blocked",
    "unknown",
    "succeeded",
    "failed",
    "timed_out",
    "cancelled",
    "rejected",
]

STATES: frozenset[str] = frozenset(get_args(TaskState))
TERMINAL = TASK_TERMINAL

NON_RETRYABLE_CODES = frozenset(
    {
        "permission_denied",
        "invalid_params",
        "approval_rejected",
        "business_rule",
    }
)

# Delay(n) = min(1 * 2^(n-1), 30), n starts at 1. Callers apply jitter.
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_WAIT_SECONDS = 30.0


def transition_allowed(
    current: str,
    target: str,
    *,
    retryable: bool = False,
) -> bool:
    """Return whether a business transition is legal.

    Same-state is not a transition. Retry edges require ``retryable``.
    ``running → queued`` is intentionally absent: only the scheduler recovery
    path may requeue an attempt that never opened a side effect.
    """
    if not isinstance(current, str) or not isinstance(target, str):
        return False
    return task_transition(current, target, bool(retryable))


def retry_delay_seconds(retry_number: int, *, max_wait: float = DEFAULT_MAX_WAIT_SECONDS) -> float:
    """Backoff for the Nth retry. ``retry_number`` starts at 1."""
    # Beyond 2**1023, every finite floating-point ceiling already wins.
    return task_backoff(min(1025, max(1, int(retry_number))), float(max_wait))
