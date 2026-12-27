"""Event record model for the agent-run control plane."""

from __future__ import annotations

import asyncio
import copy
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from xcagi_core import event_offset

from app.application.agent_orchestrator.run_model_support import new_id, record_layout, utc_now_iso

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun


# Local wakeups carry no authority. Only the committed store can stop or authorize a run.
_waiters: dict[asyncio.Future, str] = {}
_lock = threading.Lock()


def watch_control(run_id: str) -> asyncio.Future:
    wake = asyncio.get_running_loop().create_future()
    with _lock:
        _waiters[wake] = run_id
    return wake


def unwatch_control(wake: asyncio.Future) -> None:
    with _lock:
        _waiters.pop(wake, None)
    wake.cancel()


def notify_control(run_id: str | None = None) -> None:
    with _lock:
        for wake, target in _waiters.items():
            if run_id is None or target == run_id:
                wake.get_loop().call_soon_threadsafe(wake.cancel)


class EventCursorExpired(ValueError):
    """A missing cursor must be resynchronised, never silently replayed as new."""

    def __init__(self, run_id: str, after_event_id: str, reason: str = "cursor_not_found"):
        super().__init__(reason)
        self.run_id, self.after_event_id, self.reason = run_id, after_event_id, reason

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": False,
            "error_code": "observation_cursor_expired",
            "reason": self.reason,
            "run_id": self.run_id,
            "resync_required": True,
            "recovery_action": "read_original_run_then_resubscribe",
        }


@dataclass
class RunEvent:
    run_id: str
    event_type: str
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: new_id("evt"))
    created_at: str = field(default_factory=utc_now_iso)
    sequence: int = 0

    def to_dict(self) -> dict[str, Any]:
        return _RUNEVENT.dump(self)


_RUNEVENT = record_layout(RunEvent, "event_id")


def run_event_from_dict(data: dict[str, Any]) -> RunEvent:
    return _RUNEVENT.restore(data)


def sequence_run_events(run: AgentRun) -> None:
    """Assign committed order after evidence merge, independent of source clocks."""
    # Validate before mutating anything. A loaded history gap is evidence of
    # missing events, not permission to renumber the surviving records.
    events_after(run.run_id, run.events)
    by_step: dict[str, list[dict[str, Any]]] = {}
    observation_count = 0
    for ordinal, event in enumerate(run.events, 1):
        if not event.sequence:
            event.sequence = ordinal
        if (
            event.event_type == "observation.recorded"
            and event.data.get("protocol") == "xcagi.observation.v1"
        ):
            observation_count += 1
            by_step.setdefault(str(event.data.get("step_id") or ""), []).append(
                {**copy.deepcopy(event.data), "sequence": event.sequence}
            )
    # Step observations are a view of the same persisted event, not a second
    # task ledger. A stale worker cannot discard an already committed sample.
    for step in run.steps:
        original = [
            row for row in step.observations if row.get("protocol") != "xcagi.observation.v1"
        ]
        step.observations = original + by_step.get(step.step_id, [])
    if observation_count:
        run.metadata["observation_count"] = observation_count


def events_after(
    run_id: str, events: list[RunEvent], after_event_id: str | None = None
) -> list[RunEvent]:
    """Return a validated suffix; detect missing, duplicate and reordered history."""
    offset = event_offset(run_id, events, after_event_id)
    if offset is None:
        raise EventCursorExpired(run_id, after_event_id)
    if offset < 0:
        raise EventCursorExpired(run_id, after_event_id or "", "event_history_gap")
    return events[offset:] if offset else events
