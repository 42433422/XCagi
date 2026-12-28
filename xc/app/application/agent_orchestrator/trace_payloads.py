"""Bounded trace payloads and read-only projections of original run call receipts."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from xcagi_core import (
    native_compaction_counts,
    request_context_capacity,
    tool_receipt_state,
    trace_status,
)

from app.application.agent_orchestrator.run_model_support import normalize_call_status
from app.domain.task_lifecycle.results import (
    STATE_DIMENSION_FIELDS,
    STATE_DIMENSION_PROTOCOL,
    execution_result_envelopes,
    execution_result_error,
)
from app.utils import scalars as _scalars

from .run_models import AgentRun, LLMCall, RunStatus, ToolCall

_MAX_TRACE_STRING_CHARS = 4000
_MAX_TRACE_LIST_ITEMS = 20
_MAX_TRACE_DICT_ITEMS = 40


def _event_fields(record: Any, *keys: str) -> dict[str, Any]:
    """Project only the declared public fields. Never publish the full record metadata."""
    return {key: getattr(record, key) for key in keys}


def _trace_safe_value(value: Any, *, depth: int = 0) -> Any:
    # Non-finite numbers are not JSON values; keep the display fact unknown.
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if depth >= 4:
        return str(value)[:_MAX_TRACE_STRING_CHARS]
    if isinstance(value, str):
        if len(value) <= _MAX_TRACE_STRING_CHARS:
            return value
        return value[:_MAX_TRACE_STRING_CHARS] + "...[truncated]"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_trace_safe_value(item, depth=depth + 1) for item in value[:_MAX_TRACE_LIST_ITEMS]]
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        for idx, (key, item) in enumerate(value.items()):
            if idx >= _MAX_TRACE_DICT_ITEMS:
                safe["_truncated"] = True
                break
            safe[str(key)] = _trace_safe_value(item, depth=depth + 1)
        return safe
    return str(value)[:_MAX_TRACE_STRING_CHARS]


def _resolved_user_id(*, runtime_context: dict[str, Any] | None, user_id: str | None) -> str:
    context = runtime_context or {}
    candidates = (
        context.get("local_user_id"),
        context.get("actor_id"),
        user_id,
        context.get("user_id"),
        context.get("userId"),
        context.get("uid"),
        context.get("username"),
    )
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            return text
    return "anonymous"


def _payload_data(payload: dict[str, Any]) -> dict[str, Any]:
    return _dict(payload.get("data"))


def _payload_status(payload: dict[str, Any]) -> RunStatus:
    if state := trace_status(execution_result_envelopes(payload)):
        return state
    return "failed" if execution_result_error(payload) else "completed"


def _payload_error_message(payload: dict[str, Any]) -> str:
    data = _payload_data(payload)
    return str(
        payload.get("message")
        or payload.get("error")
        or data.get("message")
        or data.get("error")
        or "Chat run failed"
    )


def _iter_payload_dicts(payload: dict[str, Any], *, max_depth: int = 3) -> Iterator[dict[str, Any]]:
    stack: list[tuple[dict[str, Any], int]] = [(payload, 0)]
    seen: set[int] = set()
    while stack:
        item, depth = stack.pop(0)
        item_id = id(item)
        if item_id in seen:
            continue
        seen.add(item_id)
        yield item
        if depth >= max_depth:
            continue
        for key in ("data", "payload", "result"):
            nested = item.get(key)
            if isinstance(nested, dict):
                stack.append((nested, depth + 1))


def _attach_run_id(payload: dict[str, Any], run_id: str) -> dict[str, Any]:
    identity = {"run_id": run_id, "agent_run_id": run_id}
    payload.update(identity)
    data = payload.get("data")
    if isinstance(data, dict):
        data.update(identity)
    else:
        payload["data"] = identity
    return payload


_coerce_trace_int = _scalars.coerce_int

_coerce_trace_float = _scalars.coerce_float


def agent_node_output(run: Any, node_id: str, *, include_run_error: bool = True) -> dict[str, Any]:
    from copy import deepcopy

    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    final_output = getattr(run, "final_output", None)
    node_outputs = dict((final_output or {}).get("node_outputs") or {})
    output = deepcopy(node_outputs.get(node_id) or {})
    for step in getattr(run, "steps", []) or []:
        if str(getattr(step, "node_id", "")) == node_id:
            from app.application.agent_orchestrator.result_verification import verified_step_output
            from app.application.agent_orchestrator.run_models import AgentStep

            if isinstance(run, AgentRun) and isinstance(step, AgentStep):
                output = verified_step_output(run, step)
            elif not output:
                output = deepcopy(getattr(step, "output", {}) or {})
            break
    if not output:
        output = {
            "success": False,
            "error_code": "execution_receipt_missing",
            "message": "原执行回执缺失，不能根据任务状态推定业务成功",
        }
    for call in reversed(getattr(run, "tool_calls", []) or []):
        if str(getattr(call, "node_id", "")) != node_id:
            continue
        metadata = getattr(call, "metadata", {}) or {}
        verification = metadata.get("verification") or {}
        status = verification.get("status")
        if (
            metadata.get("verification_contract")
            and verification.get("accepted") is False
            and status in {"failed", "inconclusive"}
            and output.get("success") is True
        ):
            # The HTTP projection must not promote a raw tool receipt rejected
            # by its host verifier. The original receipt stays on the run.
            output.update(
                success=False,
                error_code=f"result_verification_{status}",
                message="工具结果尚未通过独立核验，请核对原操作结果，勿重复提交。",
                verification_code=str(verification.get("code") or ""),
                retryable=False,
                reconciliation_required=True,
                outcome="unknown",
            )
        break
    if (
        include_run_error
        and not output.get("success")
        and getattr(run, "error", False)
        and not output.get("message")
    ):
        output["message"] = getattr(run, "error", False)
    run_id = str(getattr(run, "run_id", "") or "")
    if run_id:
        output["run_id"] = run_id
        output["agent_run_id"] = run_id
    output["agent_status"] = str(getattr(run, "status", "") or "")
    output["state_dimensions"] = (
        run_state_dimensions(run)
        if isinstance(run, AgentRun)
        else {
            "state_protocol": STATE_DIMENSION_PROTOCOL,
            **dict.fromkeys(STATE_DIMENSION_FIELDS, "unknown"),
        }
    )
    metadata = getattr(run, "metadata", {})
    metadata = metadata if isinstance(metadata, dict) else {}
    context = metadata.get("task_context") or {}
    runtime = metadata.get("runtime_context") or {}
    output["task_id"] = str(context.get("task_id") or runtime.get("task_id") or run_id)
    output["root_run_id"] = str(context.get("root_run_id") or run_id)
    for key in ("turn_id", "client_request_id"):
        if value := context.get(key) or runtime.get(key):
            output[key] = str(value)
    if isinstance(metadata.get("verification"), dict):
        output["verification"] = deepcopy(metadata["verification"])
    if output["agent_status"] != "completed" or execution_result_error(output):
        output["success"] = False
    return output


PROTOCOL = "xcagi.call-receipt.v1"
_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> int | float | None:
    if type(value) is int:
        return value if value >= 0 else None
    return value if type(value) is float and math.isfinite(value) and value >= 0 else None


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _digest(value: Any) -> str | None:
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    try:
        return canonical_hash(value)
    except (TypeError, ValueError, OverflowError, RecursionError):
        # Old SQL snapshots accept non-finite values. Do not invent a digest
        # after coercing their content, or make the original receipt unreadable.
        return None


def _error_code(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
            return value
    return ""


def _time(value: Any) -> str | None:
    try:
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (
                parsed.replace(tzinfo=UTC).isoformat()
                if parsed.tzinfo is None
                else parsed.astimezone(UTC).isoformat()
            )
        if type(value) in (int, float):
            return datetime.fromtimestamp(value, UTC).isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def _run_identity(run: AgentRun) -> dict:
    from app.application.agent_orchestrator.task_context import ensure_run_trace
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    context = _dict(run.metadata.get("runtime_context"))
    trace = ensure_run_trace(run, live=False)
    return {
        "task_id": trace["task_id"],
        "run_id": run.run_id,
        "parent_run_id": str(context.get("parent_run_id") or ""),
        "tenant_id": tenant_id_of_run(run),
        "user_id": run.user_id,
        "mod_id": mod_id_of_run(run),
        "trace_id": trace["trace_id"],
    }


def _base(identity: dict, kind: str, call_id: str, request_id: str, metadata: dict) -> dict:
    observation = _dict(metadata.get("observation"))
    return {
        "protocol": PROTOCOL,
        "kind": kind,
        "call_id": call_id,
        "request_id": request_id,
        **identity,
        "span_id": str(observation.get("span_id") or metadata.get("span_id") or ""),
        "attempt": _count(metadata.get("attempt", metadata.get("attempt_count"))),
        "replay_allowed": False,
    }


def _tool_receipt(identity: dict, call: ToolCall, report: dict) -> dict:
    metadata, output = call.metadata, call.output
    contract = _dict(metadata.get("verification_contract"))
    display_only = metadata.get("source") in {"xiaox_child_receipt", "codex_child_receipt"}
    if display_only:
        report = {}
    state, wait_reason, reconcile = tool_receipt_state(
        normalize_call_status(call.status), metadata, output,
        execution_result_envelopes(output),
        execution_result_envelopes(output, include_execution=True),
    )
    return {
        **_base(identity, "tool", call.call_id, str(metadata.get("request_id") or ""), metadata),
        "step_id": call.step_id,
        "logical_call_id": str(metadata.get("idempotency_key") or call.call_id),
        "target": {
            "tool_id": call.tool_id,
            "action": call.action,
            "version": str(contract.get("tool_version") or ""),
        },
        "execution": {
            "status": state,
            "wait_reason": wait_reason,
            "error_code": _error_code(metadata.get("error_code"), output.get("error_code")),
        },
        "verification": {
            "status": str(report.get("status") or "not_verified"),
            "accepted": report.get("accepted") is True,
            "report_sha256": str(report.get("report_sha256") or ""),
        },
        "reconciliation_required": reconcile,
        "usage": {**dict.fromkeys(_TOKEN_FIELDS), "cost_units": _number(call.cost_units)},
        "timing": {
            "started_at": _time(call.started_at),
            "finished_at": _time(call.finished_at),
            "duration_ms": _number(call.duration_ms) if call.finished_at else None,
        },
        "evidence": {
            "source": "agent_runs.tool_calls.display_projection"
            if display_only
            else "agent_runs.tool_calls",
            "display_only": display_only,
            "child_run_id": str(metadata.get("child_run_id") or ""),
            "child_call_id": str(metadata.get("child_call_id") or ""),
            "input_sha256": ""
            if display_only
            else contract.get("input_sha256") or _digest(call.params),
            "output_sha256": (
                _dict(metadata.get("child_verification")).get("output_sha256") or ""
                if display_only
                else metadata.get("verification_output_sha256")
                or (_digest(output) if output else "")
            ),
            "receipt_sha256": _digest(call.to_dict()),
        },
    }


def _model_receipt(
    identity: dict, request_id: str, request: dict | None, call: LLMCall | None
) -> dict:
    metadata = request if request is not None else _dict(call.metadata if call else None)
    raw_trace = _dict(metadata.get("raw_trace"))
    state = request.get("state") if request is not None else call.status if call else None
    status = normalize_call_status("running" if state == "reserved" else state)
    # A zero-valued dataclass alone is not metering evidence.
    ledger = _dict(metadata.get("usage_ledger"))
    if request is not None:
        usage = _dict(request.get("usage"))
    elif call and not raw_trace and (
        metadata.get("usage_key") or metadata.get("usage_ledger")
        or any(getattr(call, key) for key in _TOKEN_FIELDS)
    ):
        usage = {key: getattr(call, key) for key in _TOKEN_FIELDS}
    else:
        usage = _dict(raw_trace.get("usage")) or raw_trace
    tokens = {
        "prompt_tokens": _count(
            usage.get("prompt_tokens", usage.get("promptTokens", usage.get("input_tokens")))
        ),
        "completion_tokens": _count(
            usage.get("completion_tokens", usage.get("completionTokens", usage.get("output_tokens")))
        ),
        "total_tokens": _count(usage.get("total_tokens", usage.get("totalTokens"))),
    }
    cost = metadata.get("cost_units")
    if request is None and call:
        metered = ledger or call.cost_units or any(v is not None for v in tokens.values())
        fallback = call.cost_units if metered else None
        cost = raw_trace.get("cost_units", raw_trace.get("costUnits", fallback))
    call_id = call.call_id if call else request_id
    diagnostic = _dict(metadata.get("diagnostic"))
    latency = call.latency_ms if call and call.latency_ms else None
    latency = raw_trace.get("latency_ms", raw_trace.get("latencyMs", latency))
    latency = _dict(metadata.get("observation")).get("duration_ms", latency)
    return {
        **_base(identity, "model", call_id, request_id, metadata),
        "step_id": str(metadata.get("step_id") or raw_trace.get("step_id") or ""),
        "logical_call_id": str(
            metadata.get("request_group") or raw_trace.get("request_group") or call_id
        ),
        "target": {
            "provider_id": str(metadata.get("provider_id") or (call.provider_id if call else "")),
            "requested_model": str(
                metadata.get("requested_model")
                or metadata.get("model")
                or (call.model if call else "")
            ),
            "observed_model": str(
                metadata.get("observed_model") or raw_trace.get("observed_model") or ""
            ),
            "model_identity_verified": metadata.get("model_identity_verified") is True,
        },
        "execution": {
            "status": status,
            "wait_reason": "",
            "purpose": str(metadata.get("purpose") or "execution"),
            "error_code": _error_code(
                metadata.get("error_code"),
                diagnostic.get("error_code"),
                diagnostic.get("failure_kind"),
                raw_trace.get("error_code"),
            ),
        },
        "verification": {"status": "not_applicable", "accepted": False, "report_sha256": ""},
        "reconciliation_required": status == "unknown",
        "usage": {
            **tokens,
            "cost_units": _count(cost),
            "billing_status": str(call.billing_status if call else ""),
            "billing_source": str(call.billing_source if call else ""),
            "usage_key": str(metadata.get("usage_key") or ledger.get("usage_key") or ""),
        },
        "timing": {
            "started_at": _time(metadata.get("started_at") or raw_trace.get("started_at")),
            "recorded_at": _time(call.created_at) if call else None,
            "finished_at": _time(metadata.get("finished_at")),
            "duration_ms": _number(metadata.get("duration_ms", latency)),
        },
        "evidence": {
            "source": "agent_runs.metadata.xiaox_runtime.model_requests"
            if request is not None
            else "agent_runs.llm_calls",
            "provider_response_id": str(metadata.get("provider_response_id") or ""),
            "receipt_sha256": _digest(
                request if request is not None else call.to_dict() if call else {}
            ),
        },
    }


def project_call_receipts(run: AgentRun) -> list[dict[str, Any]]:
    """Project only this already-authorized run; never fetch children or perform I/O."""
    from app.application.agent_orchestrator.result_verification import summarize_verification

    reports = {row["step_id"]: row for row in summarize_verification(run)["steps"]}
    requests = _dict(_dict(run.metadata.get("xiaox_runtime")).get("model_requests"))
    if not (run.tool_calls or run.llm_calls or requests):
        return []
    identity = _run_identity(run)
    latest = {call.step_id: call.call_id for call in run.tool_calls}
    receipts = []
    for call in run.tool_calls:
        report = reports.get(call.step_id, {}) if latest[call.step_id] == call.call_id else {}
        receipts.append(_tool_receipt(identity, call, report))
    models = {call.call_id: call for call in run.llm_calls}
    aliases: dict[str, list[str]] = {}
    request_ids = {}
    ambiguous = set()
    for call in models.values():
        key = call.call_id
        trace = _dict(call.metadata.get("raw_trace"))
        request_ids[key] = str(call.metadata.get("request_id") or trace.get("request_id") or "")
        matches = {candidate for candidate in (key, request_ids[key]) if candidate in requests}
        if len(matches) > 1:
            ambiguous.add(key)
        for candidate in matches:
            aliases.setdefault(candidate, []).append(key)

    def append(request_id, request, call, conflict):
        row = _model_receipt(identity, request_id, request, call)
        if conflict:
            row["execution"].update(status="unknown", error_code="model_receipt_identity_conflict")
            row["reconciliation_required"] = True
            if request is not None:
                row["evidence"]["conflicting_call_ids"] = conflict
        receipts.append(row)

    conflicted = set()
    for key, request in requests.items():
        if not isinstance(request, dict):
            continue
        candidates = aliases.get(str(key), [])
        if len(candidates) == 1 and candidates[0] not in ambiguous:
            append(str(key), request, models[candidates[0]], None)
            request_ids.pop(candidates[0], None)
        else:
            conflicted.update(candidates)
            append(str(key), request, None, candidates)
    for key, request_id in request_ids.items():
        append(request_id, None, models[key], key in conflicted)
    return receipts


def runtime_model_observation(run: AgentRun) -> dict[str, Any]:
    """Read public model facts from original requests; never meter this view again."""
    requests = _dict(_dict(run.metadata.get("xiaox_runtime")).get("model_requests"))
    # Prefer the latest admission, retaining last-insertion order for ties.
    request_id, request = max(
        ((key, row) for key, row in reversed(requests.items())
         if isinstance(row, dict) and row.get("purpose", "execution") == "execution"),
        key=lambda pair: _number(pair[1].get("started_at")) or 0,
        default=("", {}),
    )
    call = {call.call_id: call for call in run.llm_calls}.get(request_id)
    verified = request.get("model_identity_verified") is True
    provider = str(request.get("provider_id") or "")
    model = str(request.get("observed_model") or "") if verified else ""
    usage = _dict(request.get("usage"))
    observation = _dict(request.get("observation"))
    trace = {
        "protocol": PROTOCOL,
        "source": "agent_runs.model_observation",
        "display_only": True,
        "run_id": run.run_id,
        "request_id": request_id,
        "call_id": call.call_id if call is not None else request_id,
        "provider_id": provider,
        "provider": provider,
        "model": model,
        "requested_model": str(request.get("model") or ""),
        "model_identity_verified": verified,
        "status": normalize_call_status(request.get("state")),
        "termination_reason": str(request.get("termination_reason") or "unknown"),
        "attempt": _count(request.get("attempt")),
        "latency_ms": _number(observation.get("duration_ms")),
        **{key: _count(usage.get(key)) for key in _TOKEN_FIELDS},
        "cost_units": _count(request.get("cost_units")),
    }
    completed, incomplete, interrupted = native_compaction_counts(run.events)
    return {
        "provider": provider,
        "model": model,
        "llm_trace": trace,
        "context_capacity": request_context_capacity(request_id, request),
        "context_compression": {
            "source": "agent_runs.native_lifecycle",
            "completed_count": completed,
            "incomplete_count": incomplete,
            "interrupted_count": interrupted,
            # The SDK item attests neither its own failure nor before/after savings.
            # A failed containing turn is not proof that the compaction itself failed.
            "failed_count": None,
            "tokens_saved": None,
        },
    }
