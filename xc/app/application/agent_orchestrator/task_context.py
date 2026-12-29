"""Durable task identity and workspace metadata for AgentRun."""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from xcagi_core import source_task_root, task_descriptor, valid_recovery_time

from app.utils.scalars import coerce_int

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun


_TRACE_FIELDS = ("trace_id", "span_id", "request_id", "trace_flags", "trace_state")


def task_id_of_run(run: AgentRun | None) -> str:
    """Read the persisted task identity, including the pre-task-ledger fallback."""
    if run is None:
        return ""
    context = run.metadata.get("task_context")
    if isinstance(context, dict):
        return str(context.get("task_id") or run.run_id)
    return run.run_id


def ensure_run_trace(run: AgentRun, *, bind: bool = False, live: bool = True) -> dict[str, str]:
    """Bind durable observations to server context, never caller-supplied task fields."""
    from app.neuro_bus.tracer import NeuroTracer, get_trace_context
    from app.utils.operational_errors import BOUNDARY_ERRORS

    current = get_trace_context() if live else {}
    if bind and not run.metadata.get("trace_id"):
        if not current.get("trace_id"):
            try:
                anchor = NeuroTracer().start_span("agent.run.created", tags={"run_id": run.run_id})
                try:
                    with anchor.context():
                        current = get_trace_context()
                finally:
                    anchor.finish()
            except BOUNDARY_ERRORS:
                # Business task creation remains available if optional SDK
                # setup fails; a generated correlation is unsampled by default.
                pass
        run.metadata["trace_id"] = current.get("trace_id") or uuid4().hex
        run.metadata["span_id"] = current.get("span_id") or uuid4().hex[:16]
        for key in _TRACE_FIELDS[2:]:
            if key in current:
                run.metadata[key] = current[key]
    context = {k: str(run.metadata[k]) for k in _TRACE_FIELDS if run.metadata.get(k)}
    # Older persisted runs must keep exact CAS evidence. Canonicalize the
    # observation view deterministically without rewriting their old snapshot.
    for key, length in (("trace_id", 32), ("span_id", 16)):
        raw = context.get(key, "")
        if not re.fullmatch(rf"[0-9a-f]{{{length}}}", raw) or int(raw, 16) == 0:
            context[key] = uuid5(NAMESPACE_URL, f"xcagi.{key}:{raw or run.run_id}").hex[:length]
    if current.get("trace_id") == context["trace_id"]:
        context.update(current)
    context.setdefault("trace_flags", "00")
    context["run_id"] = run.run_id
    context["task_id"] = task_id_of_run(run)
    return context


@contextmanager
def observe_run_phase(run: AgentRun, phase: str) -> Iterator[None]:
    """Measure active segments; persisted totals never subtract clocks across restarts."""
    from app.neuro_bus.tracer import NeuroTracer, SpanStatus, TraceContext, get_trace_context
    from app.utils.operational_errors import BOUNDARY_ERRORS

    with ExitStack() as scopes:
        span = None
        try:
            context = ensure_run_trace(run)
            current_id = get_trace_context().get("request_id")
            if current_id:
                context["request_id"] = current_id
            scopes.enter_context(TraceContext(**{k: context.get(k) for k in _TRACE_FIELDS}))
            span = NeuroTracer().start_span(f"agent.{phase}", tags={"run_id": run.run_id})
            scopes.enter_context(span.context())
        except BOUNDARY_ERRORS:
            scopes.close()
            span = None
        phase_returned = False
        try:
            yield
            phase_returned = True
        finally:
            exception_type = None if phase_returned else sys.exc_info()[0]
            error_type = exception_type.__name__ if exception_type is not None else ""
            try:
                if span is not None:
                    failed = bool(error_type) or run.status in {
                        "failed", "blocked", "rejected", "unknown", "timed_out"
                    }
                    cancelled = run.status == "cancelled" or error_type in {"CancelledError", "GeneratorExit"}
                    outcome = SpanStatus.ERROR if failed else SpanStatus.OK
                    span.finish(SpanStatus.CANCELLED if cancelled else outcome)
                    duration = span.duration_ms or 0.0
                    previous = run.metadata.get("active_duration_ms", 0)
                    total = round((previous if valid_recovery_time(previous) else 0) + duration, 3)
                    run.metadata["active_duration_ms"] = total
                    from app.application.agent_orchestrator.run_terminal_metrics import (
                        observed_source_sha,
                    )

                    details: dict[str, Any] = {
                        "phase": phase,
                        "phase_duration_ms": duration,
                        "duration_ms": total,
                        "duration_scope": "active",
                        "status": run.status,
                        "parent_span_id": span.parent_id or "",
                        "source_sha": observed_source_sha(),
                    }
                    if cancelled or failed:
                        code = "agent_phase_failed" if error_type else "agent_run_" + run.status
                        details.update(
                            error_code="agent_phase_cancelled" if cancelled else code,
                            error_type=error_type,
                        )
                    run.add_event("run.observed", "执行阶段观测已记录", details)
            except BOUNDARY_ERRORS:
                # Optional telemetry must not replace a business exception or
                # cause a committed tool to be retried.
                pass


def build_task_context(
    run: AgentRun,
    runtime_context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Normalize caller context into a stable, non-secret task descriptor."""
    incoming = runtime_context if type(runtime_context) is dict else dict(runtime_context or {})
    context: dict[str, Any] = task_descriptor(run, incoming, run.metadata.get("task_context"))
    context["attempt"] = max(1, coerce_int(context["attempt"]))
    return context


def apply_task_context(
    run: AgentRun,
    runtime_context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Attach a durable task descriptor without recording secrets or tool tokens."""
    task_context = build_task_context(run, runtime_context)
    run.metadata["task_context"] = task_context
    ensure_run_trace(run, bind=True)
    return task_context


def task_context_of(run: AgentRun) -> dict[str, Any]:
    existing = run.metadata.get("task_context")
    if isinstance(existing, dict):
        return dict(existing)
    runtime = run.metadata.get("runtime_context")
    return build_task_context(run, runtime if isinstance(runtime, dict) else {})


__all__ = ["apply_task_context", "build_task_context", "task_context_of", "task_id_of_run"]


class SourceTaskIdentityError(ValueError):
    pass


def source_task_context(run: AgentRun) -> dict[str, Any]:
    """Learning may use only the task identity frozen on its exact SQL source."""
    task = run.metadata.get("task_context")
    legacy = source_task_root(task, run.metadata, run.intent)
    if legacy is None or not isinstance(task, dict):
        raise SourceTaskIdentityError("source_task_identity_unavailable")
    return {**task, "root_run_id": run.run_id} if legacy else dict(task)
