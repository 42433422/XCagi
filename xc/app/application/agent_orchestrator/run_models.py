from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from app.application.agent_orchestrator.business_harness import harness_event_context
from app.application.agent_orchestrator.run_events import _RUNEVENT, RunEvent
from app.application.agent_orchestrator.run_events import run_event_from_dict as run_event_from_dict
from app.application.agent_orchestrator.run_model_support import (
    CallStatus,
    new_id,
    normalize_call_status,
    record_layout,
    utc_now_iso,
)
from app.application.agent_orchestrator.run_model_support import (
    coerce_float as _coerce_float,
)
from app.application.agent_orchestrator.run_model_support import (
    coerce_int as _coerce_int,
)
from app.domain.task_lifecycle.machine import TaskState

RunStatus = TaskState | Literal["planning", "retrying", "claimed", "waiting_user", "completed"]

AgentStepStatus = Literal[
    "pending",
    "running",
    "retrying",
    "waiting_user",
    "completed",
    "failed",
    "skipped",
]

ToolCallStatus = CallStatus
LLMCallStatus = CallStatus
RetrievalCallStatus = Literal["completed", "failed"]
MemoryReferenceStatus = Literal["completed", "failed"]


@dataclass(frozen=True)
class RunContextScope:
    """Persisted conversation scope, distinct from a Mod authorization binding."""

    tenant_id: str
    mod_id: str
    session_id: str
    revision: int

    def matches(self, run: AgentRun) -> bool:
        saved = run.metadata.get("runtime_context") or {}
        return (
            isinstance(saved, dict)
            and str(saved.get("tenant_id")) == self.tenant_id
            and str(saved.get("mod_id") or saved.get("active_mod_id") or "") == self.mod_id
            and str(saved.get("session_id") or saved.get("conversation_id") or "")
            == self.session_id
            and saved.get("_conversation_revision") == self.revision
        )


@dataclass
class AgentStep:
    node_id: str
    tool_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    risk: str = "low"
    idempotent: bool = False
    description: str = ""
    depends_on: list[str] = field(default_factory=list)
    step_id: str = field(default_factory=lambda: new_id("step"))
    status: AgentStepStatus = "pending"
    output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    attempt_count: int = 0
    max_repair_attempts: int = 0
    observations: list[dict[str, Any]] = field(default_factory=list)
    repair_history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return _AGENTSTEP.dump(self)


_AGENTSTEP = record_layout(AgentStep,
    "step_id", status=("raw", "pending"), depends_on=("list", list),
    observations=("objects", None), repair_history=("objects", None),
)
agent_step_from_dict = _AGENTSTEP.restore


@dataclass
class ToolCall:
    step_id: str
    node_id: str
    tool_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    status: ToolCallStatus = "running"
    output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    cost_units: int = 0
    permission: str = ""
    call_id: str = field(default_factory=lambda: new_id("call"))
    started_at: str = field(default_factory=utc_now_iso)
    finished_at: str = ""
    duration_ms: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _TOOLCALL.dump(self)


_TOOLCALL = record_layout(ToolCall, "call_id", status=("status", (normalize_call_status, "running")))
tool_call_from_dict = _TOOLCALL.restore


@dataclass
class LLMCall:
    provider_id: str = ""
    provider: str = ""
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    cost_units: int = 0
    billing_status: str = ""
    billing_source: str = ""
    status: LLMCallStatus = "completed"
    error: str = ""
    call_id: str = field(default_factory=lambda: new_id("llm"))
    created_at: str = field(default_factory=utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _LLMCALL.dump(self)


_LLMCALL = record_layout(LLMCall,
    "call_id", status=("status", (normalize_call_status, "completed")),
    latency_ms=("convert", _coerce_float),
    **dict.fromkeys(("prompt_tokens", "completion_tokens", "total_tokens", "cost_units"), ("convert", _coerce_int)),
)
llm_call_from_dict = _LLMCALL.restore


@dataclass
class RetrievalCall:
    query: str = ""
    retriever: str = "rag"
    source: str = ""
    top_k: int = 0
    chunks: list[dict[str, Any]] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    status: RetrievalCallStatus = "completed"
    error: str = ""
    call_id: str = field(default_factory=lambda: new_id("ret"))
    created_at: str = field(default_factory=utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _RETRIEVALCALL.dump(self)


_RETRIEVALCALL = record_layout(RetrievalCall,
    "call_id", top_k=("convert", _coerce_int), status=("result", "completed"),
)
retrieval_call_from_dict = _RETRIEVALCALL.restore


@dataclass
class MemoryReference:
    query: str = ""
    memory_type: str = "user_memory"
    source: str = ""
    hits: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    status: MemoryReferenceStatus = "completed"
    error: str = ""
    reference_id: str = field(default_factory=lambda: new_id("mem"))
    created_at: str = field(default_factory=utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _MEMORYREFERENCE.dump(self)


_MEMORYREFERENCE = record_layout(MemoryReference,
    "reference_id", memory_type=("type", "user_memory"), status=("result", "completed"),
)
memory_reference_from_dict = _MEMORYREFERENCE.restore


@dataclass
class AgentArtifact:
    artifact_type: str
    name: str = ""
    source: str = ""
    uri: str = ""
    mime_type: str = ""
    summary: str = ""
    fields: list[dict[str, Any]] = field(default_factory=list)
    preview: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    artifact_id: str = field(default_factory=lambda: new_id("art"))
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return _AGENTARTIFACT.dump(self)


_AGENTARTIFACT = record_layout(AgentArtifact, "artifact_id", artifact_type=("type", ""), uri=("file_path", ""))
artifact_from_dict = _AGENTARTIFACT.restore


@dataclass
class AgentRun:
    user_id: str
    message: str
    run_id: str = field(default_factory=lambda: new_id("run"))
    status: RunStatus = "queued"
    plan_id: str = ""
    intent: str = ""
    steps: list[AgentStep] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    llm_calls: list[LLMCall] = field(default_factory=list)
    retrieval_calls: list[RetrievalCall] = field(default_factory=list)
    memory_references: list[MemoryReference] = field(default_factory=list)
    artifacts: list[AgentArtifact] = field(default_factory=list)
    events: list[RunEvent] = field(default_factory=list)
    final_output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def touch(self) -> None:
        self.updated_at = utc_now_iso()

    def add_event(
        self,
        event_type: str,
        message: str = "",
        data: dict[str, Any] | None = None,
        *,
        event_id: str | None = None,
    ) -> RunEvent:
        from app.application.agent_orchestrator.task_context import ensure_run_trace
        from app.application.agent_orchestrator.trace_observation import stamp_event

        context = ensure_run_trace(self, bind=event_type == "run.created" and not self.events)
        payload = {"harness": harness_event_context(self), **context, **dict(data or {})}
        payload.update(run_id=self.run_id, trace_id=context["trace_id"], task_id=context["task_id"])
        if event_type == "run.failed":
            payload.setdefault("error_code", "agent_run_failed")
        event = RunEvent(
            run_id=self.run_id,
            event_type=event_type,
            message=message,
            data=payload,
            event_id=event_id or new_id("evt"),
        )
        stamp_event(self, event)
        self.events.append(event)
        self.touch()
        # Logging is observational; failure here must never retry committed tools.
        import logging

        from app.utils.operational_errors import BOUNDARY_ERRORS

        observation: dict[str, Any] = {
            key: payload[key]
            for key in (
                "trace_id",
                "span_id",
                "parent_span_id",
                "request_id",
                "task_id",
                "run_id",
                "step_id",
                "node_id",
                "call_id",
                "attempt",
                "duration_ms",
                "duration_scope",
                "error_code",
                "error_type",
            )
            if key in payload
        }
        try:
            logging.getLogger(__name__).info(
                "agent.execution.%s",
                event_type,
                extra={
                    "extra_data": {
                        **observation,
                        "event_id": event.event_id,
                        "status": self.status,
                    }
                },
            )
        except BOUNDARY_ERRORS:
            pass
        return event

    def to_dict(self) -> dict[str, Any]:
        return {**self._header(), **_AGENTRUN.dump(self)}

    def _header(self) -> dict[str, Any]:
        from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

        return {**self._identity(), **run_state_dimensions(self)}

    def _identity(self) -> dict[str, Any]:
        from app.application.agent_orchestrator.task_context import ensure_run_trace

        correlation = ensure_run_trace(self, live=False)
        return {
            "run_id": self.run_id,
            **{
                key: correlation[key]
                for key in ("trace_id", "span_id", "request_id")
                if key in correlation
            },
            "user_id": self.user_id,
            "message": self.message,
            "status": self.status,
        }


def same_run_snapshot(left: AgentRun, right: AgentRun) -> bool:
    """Compare the public read set under the caller's lock, including derived state."""
    if type(left) is not AgentRun or type(right) is not AgentRun:
        return left.to_dict() == right.to_dict()
    return left._header() == right._header() and bool(_AGENTRUN.matches(left, right))


def active_plan_steps(run: AgentRun, *, include_compensations: bool = False) -> list[AgentStep]:
    """Project executable steps; superseded receipts stay in the same run ledger."""
    revision = run.metadata.get("plan_revision") or {}
    superseded = set(revision.get("superseded_step_ids") or [])
    if not include_compensations:
        from app.application.agent_orchestrator.compensation import registered_compensation_steps

        superseded.update(step.step_id for step in registered_compensation_steps(run))
    return [step for step in run.steps if step.step_id not in superseded]


# Public state dimensions are derived from receipts and cannot be restored as authority.
_AGENTRUN = record_layout(AgentRun,
    ("plan_id", "intent", "steps", "tool_calls", "llm_calls", "retrieval_calls", "memory_references",
     "artifacts", "events", "final_output", "error", "metadata", "created_at", "updated_at"),
    status=("raw", "queued"), steps=("children", _AGENTSTEP),
    tool_calls=("children", _TOOLCALL), llm_calls=("children", _LLMCALL),
    retrieval_calls=("children", _RETRIEVALCALL),
    memory_references=("children", _MEMORYREFERENCE),
    artifacts=("children", _AGENTARTIFACT), events=("children", _RUNEVENT),
)
agent_run_from_dict = _AGENTRUN.restore
