"""Primitive value helpers shared by persisted agent-run models."""

from __future__ import annotations

import uuid
from dataclasses import MISSING, fields
from typing import TYPE_CHECKING, Any, Literal, cast, get_args

from xcagi_core import MODEL_TERMINAL_STATES as _TERMINAL
from xcagi_core import RecordLayout
from xcagi_core import merge_llm_call as merge_llm_call
from xcagi_core import preserve_model_requests as _preserve_requests
from xcagi_core import read_result_history as read_result_history
from xcagi_core import readable_plan_history as readable_plan_history
from xcagi_core import recorded_llm_usage as recorded_llm_usage
from xcagi_core import refresh_llm_totals as refresh_llm_totals

from app.utils.path_io.json_records import canonical_digest
from app.utils.scalars import coerce_float as coerce_float
from app.utils.scalars import coerce_int as coerce_int
from app.utils.time import utc_now_iso as utc_now_iso

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun

CallStatus = Literal[
    "pending", "running", "completed", "failed", "unknown", "cancelled", "waiting_user", "blocked"
]
CALL_STATUSES = frozenset(get_args(CallStatus))


def normalize_call_status(value: Any, *, default: str = "unknown") -> CallStatus:
    """Unknown or future receipt states must never deserialize as success."""
    status = default if value is None else str(value).strip().lower()
    return cast("CallStatus", status if status in CALL_STATUSES else "unknown")


_FACTORY_RULES: dict[Any, str] = {dict: "dict", list: "rows"}


def record_layout(model: Any, first: str | tuple[str, ...] = (), **overrides: tuple[str, Any]) -> RecordLayout:
    """Bind constructor defaults once. Only declared persisted fields cross the boundary."""
    columns = []
    for item in fields(model):
        if not item.init:
            continue
        key, factory = item.name, item.default_factory
        default = "" if item.default is MISSING else item.default
        if key in overrides:
            rule, default = overrides[key]
        elif factory is not MISSING:
            rule = _FACTORY_RULES.get(factory, "factory")
            default = factory
        elif isinstance(default, bool):
            rule = "flag"
        elif isinstance(default, int):
            rule = "count" if default == 1 else "int"
        else:
            rule = ""
        columns.append((key, rule, default))
    keys = {key for key, _, _ in columns}
    # An explicit field order lets the host insert computed state between persisted groups.
    projection: list[str] | tuple[str, ...]
    if isinstance(first, str):
        projection = [first, *(key for key, _, _ in columns if key != first)] if first else []
    else:
        projection = first
    if set(projection) - keys or overrides.keys() - keys:
        raise TypeError(f"unknown persisted field on {model.__name__}")
    return RecordLayout(model, columns, projection)


def project_llm_totals(run: AgentRun, output: dict, *, retained: dict | None = None) -> None:
    """SQL refreshes only fields previously published by the original trace."""
    if retained is None or "llm_calls" in output or "llm_calls" in retained:
        output["llm_calls"] = [call.to_dict() for call in run.llm_calls]
    for key in ("llm_token_total", "llm_cost_units_total", "ai_cost_units_total"):
        if retained is None or key in output or key in retained:
            output[key] = run.metadata.get(key, 0)


def preserve_model_requests(run: AgentRun, previous: AgentRun, *, compare_and_swap: bool) -> None:
    """Keep gateway request evidence; only the original snapshot CAS may settle it."""
    _preserve_requests(run.metadata, previous.metadata, compare_and_swap, _TERMINAL, canonical_digest)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"
