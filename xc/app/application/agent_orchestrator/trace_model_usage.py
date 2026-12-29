"""Decode model calls and record accounting through explicit ledger and budget ports."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import xcagi_core

from app.application.agent_orchestrator.task_models import usage_scope_of_run
from app.utils.operational_errors import RECOVERABLE_ERRORS

from .run_model_support import (
    merge_llm_call,
    normalize_call_status,
    project_llm_totals,
    recorded_llm_usage,
    refresh_llm_totals,
)
from .run_models import AgentRun, LLMCall
from .trace_payloads import (
    _coerce_trace_float,
    _coerce_trace_int,
    _event_fields,
    _iter_payload_dicts,
    _trace_safe_value,
)

_ATTEMPT_FIELDS = ("request_group", "attempt", "trace_id", "span_id")
_RESULT_FIELDS = ("error_code", "provider_response_id", "started_at", "finished_at")
_TRACE_METADATA = _ATTEMPT_FIELDS + _RESULT_FIELDS
_SOURCE_FIELDS = (
    "call_id", "callId", "request_id", "requestId", *_ATTEMPT_FIELDS,
    "status", "state", "error", *_RESULT_FIELDS,
)
_TOKEN_FIELDS = {"prompt_tokens": "promptTokens", "completion_tokens": "completionTokens", "total_tokens": "totalTokens"}
_BILLING_FIELDS = ("billing_status", "billing_source")
_MODEL_FIELDS = ("provider_id", "provider", "model", *_TOKEN_FIELDS)


def _iter_llm_trace_payloads(payload: dict[str, Any], *, rows=None) -> Iterator[dict[str, Any]]:
    source = _iter_payload_dicts(payload) if rows is None else rows
    yield from xcagi_core.model_trace_sources(source, _SOURCE_FIELDS)


def _llm_call_from_trace(trace: dict[str, Any]) -> LLMCall | None:
    from app.infrastructure.billing.model_usage import estimate_llm_cost_units

    if (
        trace.get("protocol") == "xcagi.call-receipt.v1"
        and trace.get("source") == "agent_runs.model_observation"
        and trace.get("display_only") is True
    ):
        # Public readback is not another physical request. Its original gateway
        # already reserved and settled usage in the authoritative SQL ledger.
        return None

    def text(*keys: str, default: str = "") -> str:
        for key in keys:
            if value := trace.get(key):
                return str(value).strip()
        return default

    provider_id = text("provider_id", "providerId")
    provider = text("provider", "provider_name", "providerName", default=provider_id)
    model = text("model", "model_name", "modelName")
    tokens: dict[str, Any] = {k: _coerce_trace_int(trace.get(k, trace.get(alias))) for k, alias in _TOKEN_FIELDS.items()}
    raw_cost = trace.get("cost_units", trace.get("costUnits"))
    cost_units = estimate_llm_cost_units(**tokens) if raw_cost is None else _coerce_trace_int(raw_cost)
    error = str(trace.get("error") or "")
    default = "unknown" if "status" in trace or "state" in trace else ("failed" if error else "completed")
    status = normalize_call_status(trace.get("status", trace.get("state")), default=default)
    request_id = text("request_id", "requestId")
    call_id = text("call_id", "callId", default=request_id)
    if not any((provider_id, provider, model, *tokens.values(), error, call_id)):
        return None
    fields: dict[str, Any] = {"call_id": call_id} if call_id else {}
    return LLMCall(
        provider_id=provider_id,
        provider=provider,
        model=model,
        **tokens,
        **fields,
        latency_ms=_coerce_trace_float(trace.get("latency_ms", trace.get("latencyMs"))),
        cost_units=cost_units,
        billing_status=text("billing_status", "billingStatus") or ("metered" if cost_units else "unmetered"),
        billing_source=text("billing_source", "billingSource") or "estimated_token_units",
        status=status,
        error=error,
        metadata={
            "raw_trace": _trace_safe_value(trace),
            **({"request_id": request_id} if request_id else {}),
            **{k: _trace_safe_value(trace[k]) for k in _TRACE_METADATA if k in trace},
        },
    )


def _extract_llm_calls(payload: dict[str, Any], *, rows=None) -> list[LLMCall]:
    calls: list[LLMCall] = []
    traces = _iter_llm_trace_payloads(payload, rows=rows)
    incoming = (call for trace in traces if (call := _llm_call_from_trace(trace)) is not None)
    xcagi_core.merge_model_calls(calls, incoming, merge_llm_call, None)
    return calls


def _record_llm_usage_entry(run: AgentRun, call: LLMCall) -> dict[str, Any] | None:
    if call.status != "completed":
        return None
    try:
        from app.infrastructure.billing.model_usage import record_model_usage

        entry = record_model_usage(
            run_id=run.run_id,
            user_id=run.user_id,
            **_event_fields(call, *_MODEL_FIELDS, "cost_units", *_BILLING_FIELDS),
            source="agent_run.llm_trace",
            usage_key=f"{run.run_id}:{call.call_id}",
            metadata={
                "usage_scope": usage_scope_of_run(run),
                "llm_call_id": call.call_id,
                **{key: run.metadata.get(key) for key in ("channel", "source", "trace_mode")},
            },
        )
    except RECOVERABLE_ERRORS as exc:
        run.metadata["model_usage_ledger_status"] = "failed"
        run.add_event(
            "billing.record_failed",
            "LLM 用量账本写入失败",
            {**_event_fields(call, "call_id", "model", "cost_units"),
             "provider": call.provider or call.provider_id, "error": str(exc)},
        )
        return None
    call.billing_status = str(entry.get("billing_status") or call.billing_status)
    call.billing_source = str(entry.get("billing_source") or call.billing_source)
    call.metadata["usage_ledger"] = {
        "usage_id": entry.get("usage_id"),
        "usage_key": entry.get("usage_key"),
        "status": "recorded",
        "cost_units": int(entry.get("cost_units") or 0),
    }
    raw = entry.get("wallet_debit")
    wallet = dict(raw) if isinstance(raw, dict) else {}
    if wallet:
        call.metadata["wallet_debit"] = wallet
    xcagi_core.post_usage(run.metadata, entry, True)
    ok, event, message = xcagi_core.model_debit(run.metadata, wallet, call.billing_status)
    if not ok:
        run.status = "failed"
        run.error = message
    run.add_event(event, message, {
        "usage_id": entry.get("usage_id"),
        **_event_fields(call, "call_id", "model", "total_tokens", *_BILLING_FIELDS),
        "provider": call.provider or call.provider_id,
        "cost_units": entry.get("cost_units"),
        "wallet_debit": wallet,
    })
    return entry


class ModelUsageRecorder:
    def __init__(
        self,
        record_usage: Callable[[AgentRun, LLMCall], dict[str, Any] | None],
        refresh_budget: Callable[[AgentRun], None],
    ) -> None:
        self.record_usage = record_usage
        self.refresh_budget = refresh_budget

    def refresh_cost(self, run: AgentRun) -> None:
        xcagi_core.refresh_ai_cost(run.metadata)
        self.refresh_budget(run)

    def refresh(self, run: AgentRun) -> None:
        refresh_llm_totals(run)
        self.refresh_budget(run)

    def append(self, run: AgentRun, calls: list[LLMCall]) -> None:
        def observe(call: LLMCall) -> None:
            run.add_event(
                f"llm.{call.status}",
                f"记录 LLM 调用 {call.provider or call.provider_id}/{call.model}".rstrip("/"),
                _event_fields(call, "call_id", *_MODEL_FIELDS, "latency_ms", "cost_units", *_BILLING_FIELDS),
            )
            if call.status == "completed" and recorded_llm_usage(call) is None:
                self.record_usage(run, call)

        xcagi_core.merge_model_calls(run.llm_calls, calls, merge_llm_call, observe)
        if run.llm_calls:
            self.refresh(run)

    def finalize(self, run: AgentRun) -> None:
        if not run.llm_calls:
            return
        final_output = dict(run.final_output or {})
        self.refresh_cost(run)
        project_llm_totals(run, final_output)
        run.final_output = final_output
