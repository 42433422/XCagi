"""Map legacy module statuses onto the canonical task state machine."""

from __future__ import annotations

from xcagi_core import TASK_WAITING, adapted_task_transition, task_state

from app.domain.task_lifecycle.machine import TERMINAL

AGENT_TERMINAL_STATES = TERMINAL | {"completed"}
LEASED_STATES = frozenset({"running", "claimed"})
APPROVAL_STATES = frozenset({"waiting_approval"})
WAITING_STATES = TASK_WAITING
SUCCEEDED_STATES = frozenset({"succeeded", "completed"})


class LegacyTransitionError(ValueError):
    """A module tried to move a task outside the shared state machine."""


def _legacy(module: str) -> str:
    if module not in {"agent", "workflow", "employee", "ticket"}:
        raise LegacyTransitionError(f"未知任务模块: {module}")
    return module


def _token(state: str) -> str:
    return str(state or "").strip().lower()


def canonicalize(module: str, status: str) -> str:
    _legacy(module)
    token = _token(status)
    if token.isascii() and (state := task_state(module, token)):
        return state
    raise LegacyTransitionError(f"{module} 状态未纳入统一状态机: {status}")


def _adapt(module: str, current: str, target: str, retryable: bool) -> bool | None:
    source, destination = _token(current), _token(target)
    if not source.isascii() or not destination.isascii():
        return None
    return adapted_task_transition(module, source, destination, bool(retryable))


def legacy_transition_allowed(
    module: str, current: str, target: str, *, retryable: bool = False
) -> bool:
    allowed = _adapt(_legacy(module), current, target, retryable)
    if allowed is None:
        # Identify the first invalid original value only on the error path.
        canonicalize(module, current)
        canonicalize(module, target)
    return bool(allowed)


def canonical_execution_state(state: str) -> str:
    """Preserve unregistered transport values for downstream reconciliation."""
    token = _token(state)
    if not token.isascii():
        return token
    return task_state("execution", token) or token


def execution_transition_allowed(current: str, target: str, *, retryable: bool = False) -> bool:
    return bool(_adapt("execution", current, target, retryable))


def execution_requeue_allowed(current: str, *, retryable: bool = False) -> bool:
    state = str(current or "queued")
    return state == "queued" or execution_transition_allowed(state, "queued", retryable=retryable)


def assert_legacy_transition(
    module: str, current: str, target: str, *, retryable: bool = False
) -> None:
    if not legacy_transition_allowed(module, current, target, retryable=retryable):
        raise LegacyTransitionError(f"非法任务状态转换: {module} {current} → {target}")
