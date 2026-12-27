"""SQL persistence of model observations, usage receipts and their public projections."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import AgentRun, LLMCall, SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.trace_model_usage import (
    ModelUsageRecorder,
    _extract_llm_calls,
    _record_llm_usage_entry,
)
from app.domain.task_lifecycle.budget import refresh_ai_budget_metadata


def _connection(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'observations.db'}")
    try:
        yield SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    finally:
        engine.dispose()


# Distinct engines attached to the same database exercise stale writers.
@pytest.fixture
def repo(tmp_path):
    yield from _connection(tmp_path)


@pytest.fixture
def writer(tmp_path):
    yield from _connection(tmp_path)


@pytest.mark.parametrize("second_call", [False, True])
def test_sql_stale_writer_keeps_settled_model_receipts_and_costs(repo, writer, second_call):
    run = AgentRun(user_id="owner", message="original request", status="running")
    run.metadata = {
        "runtime_type": "xiaox",
        "runtime_context": {"tenant_id": "tenant"},
        "ai_cost_budget_units": 100,
        "ai_cost_units_total": 11,
    }
    repo.save(run)
    stale = writer.get(run.run_id)
    current = repo.get(run.run_id)
    first = LLMCall(
        call_id="original-request",
        model="model-a",
        prompt_tokens=10,
        completion_tokens=4,
        total_tokens=14,
        cost_units=5,
    )
    current.llm_calls.append(first)
    current.metadata.update(ai_cost_units_total=16, model_wallet_balance_units=90)
    repo.save(current)
    stale.metadata.update(context_note="late callback", model_wallet_balance_units=40)
    if second_call:
        stale.llm_calls.append(
            LLMCall(
                call_id="another-request",
                model="model-b",
                prompt_tokens=3,
                completion_tokens=6,
                total_tokens=9,
                cost_units=7,
            )
        )
        stale.metadata["ai_cost_units_total"] = 18
    writer.save(stale)
    saved = repo.get(run.run_id)
    assert saved.llm_calls[0] == first
    assert {call.call_id for call in saved.llm_calls} == (
        {"original-request", "another-request"} if second_call else {"original-request"}
    )
    assert saved.metadata["llm_call_count"] == 1 + second_call
    assert saved.metadata["llm_prompt_tokens_total"] == 10 + 3 * second_call
    assert saved.metadata["llm_completion_tokens_total"] == 4 + 6 * second_call
    assert saved.metadata["llm_token_total"] == 14 + 9 * second_call
    assert saved.metadata["llm_cost_units_total"] == 5 + 7 * second_call
    assert saved.metadata["ai_cost_units_total"] == 16 + 7 * second_call
    assert saved.metadata["ai_cost_budget_remaining_units"] == 84 - 7 * second_call
    assert saved.metadata["model_wallet_balance_units"] == 40
    assert saved.final_output == {}
    # Repeating a callback neither duplicates its receipt nor charges it again.
    writer.save(stale)
    repeated = repo.get(run.run_id)
    assert repeated.llm_calls == saved.llm_calls
    assert repeated.metadata == saved.metadata


def test_sql_model_receipt_identity_cannot_be_rewritten(repo):
    run = AgentRun(user_id="owner", message="settled request", status="running")
    run.llm_calls = [LLMCall(call_id="settled-request", total_tokens=14, cost_units=5)]
    run.metadata["ai_cost_units_total"] = 5
    original = repo.save(run)
    conflicting = repo.get(run.run_id)
    conflicting.llm_calls[0].total_tokens = 1
    conflicting.llm_calls[0].cost_units = 0
    with pytest.raises(ValueError, match="model call receipt cannot change"):
        repo.save(conflicting)
    assert repo.get(run.run_id) == original


@pytest.mark.parametrize("context_change", ["turn_id", "session_row_id"])
def test_sql_model_receipts_survive_legal_context_updates(repo, writer, context_change):
    from app.application.agent_orchestrator.runtime_context import merge_runtime_context
    from app.application.agent_orchestrator.session_renewal import renew_approval_session

    run = AgentRun(user_id="owner", message="original request", status="waiting_user")
    authorization = {
        "user_id": "owner",
        "mod_id": "mod-a",
        "account_tenant_id": "tenant",
        "account_role": "user",
        "session_row_id": 1,
    }
    run.metadata["runtime_context"] = {
        "tenant_id": "tenant",
        "turn_id": "original-turn",
        "_mod_authorization": authorization,
    }
    repo.save(run)
    stale = writer.get(run.run_id)
    current = repo.get(run.run_id)
    current.llm_calls.append(LLMCall(call_id="metered-call", total_tokens=14, cost_units=5))
    current.metadata["ai_cost_units_total"] = 5
    repo.save(current)
    if context_change == "turn_id":
        stale.metadata["runtime_context"] = merge_runtime_context(stale, {"turn_id": "next-turn"})
    else:
        renew_approval_session(
            stale,
            principal_id="owner",
            authenticated_binding={**authorization, "session_row_id": 2},
        )
    writer.save(stale)
    saved = repo.get(run.run_id)
    assert saved.metadata["runtime_context"] == stale.metadata["runtime_context"]
    assert saved.llm_calls == current.llm_calls
    assert saved.metadata["llm_token_total"] == 14
    assert saved.metadata["ai_cost_units_total"] == 5


def test_sql_redecoded_model_receipt_reuses_original_observation(repo, tmp_path, monkeypatch):

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    recorder = ModelUsageRecorder(_record_llm_usage_entry, refresh_ai_budget_metadata)
    run = AgentRun(user_id="owner", message="same provider request", status="running")
    trace = {
        "call_id": "same-request",
        "provider": "fixture",
        "model": "model-a",
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "total_tokens": 14,
        "cost_units": 5,
    }
    repo.save(run)
    first, repeated = repo.get(run.run_id), repo.get(run.run_id)
    recorder.append(first, _extract_llm_calls({"llm_trace": trace}))
    recorder.append(
        repeated, _extract_llm_calls({"llm_trace": {**trace, "observation": "redelivered"}})
    )
    assert first.llm_calls[0].created_at != repeated.llm_calls[0].created_at
    assert first.llm_calls[0].metadata["raw_trace"] != repeated.llm_calls[0].metadata["raw_trace"]
    original = repo.save(first)
    repo.save(repeated)
    saved = repo.get(run.run_id)
    assert saved.llm_calls == original.llm_calls
    assert saved.metadata["llm_call_count"] == 1
    assert saved.metadata["model_usage_entry_count"] == 1
    assert saved.metadata["model_usage_cost_units_total"] == 5
    assert saved.metadata["ai_cost_units_total"] == 5


def test_sql_late_model_ledger_receipt_completes_original_observation(repo, tmp_path, monkeypatch):
    from app.infrastructure.billing import model_usage

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    model_usage.set_model_wallet_balance("owner", 100)
    recorder = ModelUsageRecorder(_record_llm_usage_entry, refresh_ai_budget_metadata)
    run = AgentRun(user_id="owner", message="model observation", status="running")
    run.metadata.update(model_usage_entry_count=0, model_usage_cost_units_total=0)
    trace = {
        "call_id": "recorded-later",
        "model": "model-a",
        "total_tokens": 14,
        "cost_units": 5,
    }

    def unavailable(**kwargs):
        raise ConnectionError("ledger unavailable")

    repo.save(run)
    unrecorded, late = repo.get(run.run_id), repo.get(run.run_id)
    with monkeypatch.context() as failed_ledger:
        failed_ledger.setattr(model_usage, "record_model_usage", unavailable)
        recorder.append(unrecorded, _extract_llm_calls({"llm_trace": trace}))
    original = repo.save(unrecorded).llm_calls[0]
    assert "usage_ledger" not in original.metadata
    assert unrecorded.metadata["model_usage_entry_count"] == 0
    recorder.append(late, _extract_llm_calls({"llm_trace": trace}))
    assert late.llm_calls[0].billing_status == "debited"
    repo.save(late)
    settled = repo.get(run.run_id).llm_calls[0]
    assert settled.created_at == original.created_at
    assert settled.metadata["raw_trace"] == original.metadata["raw_trace"]
    assert settled.metadata["usage_ledger"]["cost_units"] == 5
    assert settled.billing_status == "debited"
    # An old callback contributes another unrecorded observation, not another
    # paid entry, and cannot remove the settlement already committed above.
    unrecorded.llm_calls.append(LLMCall(call_id="not-recorded", total_tokens=9, cost_units=7))
    unrecorded.metadata["model_wallet_balance_units"] = 17
    repo.save(unrecorded)
    saved = repo.get(run.run_id)
    assert saved.llm_calls[0] == settled
    assert saved.metadata["llm_call_count"] == 2
    assert saved.metadata["llm_cost_units_total"] == 12
    assert saved.metadata["model_usage_entry_count"] == 1
    assert saved.metadata["model_usage_cost_units_total"] == 5
    assert saved.metadata["model_wallet_balance_units"] == 17
    assert model_usage.get_model_wallet("owner")["balance_units"] == 95


@pytest.mark.parametrize("field", ["usage_id", "usage_key", "cost_units"])
def test_sql_recorded_model_ledger_identity_cannot_change(repo, field):
    run = AgentRun(user_id="owner", message="recorded model request", status="running")
    run.llm_calls = [
        LLMCall(
            call_id="recorded-call",
            total_tokens=14,
            cost_units=5,
            metadata={
                "usage_ledger": {
                    "usage_id": "original-usage",
                    "usage_key": "original-key",
                    "status": "recorded",
                    "cost_units": 5,
                }
            },
        )
    ]
    original = repo.save(run)
    conflicting = repo.get(run.run_id)
    conflicting.llm_calls[0].metadata["usage_ledger"][field] = (
        99 if field == "cost_units" else "other"
    )
    with pytest.raises(ValueError, match="model usage receipt cannot change"):
        repo.save(conflicting)
    assert repo.get(run.run_id) == original


@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.parametrize("stale_output", [False, True])
def test_sql_model_final_output_projects_all_retained_receipts(repo, terminal, stale_output):
    from app.fastapi_routes.domains.agent.route_support import public_run_dict

    recorder = ModelUsageRecorder(lambda run, call: None, refresh_ai_budget_metadata)
    run = AgentRun(user_id="owner", message="model observations", status="running")
    repo.save(run)
    first, stale = repo.get(run.run_id), repo.get(run.run_id)
    recorder.append(first, [LLMCall(call_id="first-call", total_tokens=14, cost_units=5)])
    recorder.finalize(first)
    if terminal:
        first.status = "completed"
    repo.save(first)
    recorder.append(stale, [LLMCall(call_id="second-call", total_tokens=9, cost_units=7)])
    if stale_output:
        recorder.finalize(stale)
    repo.save(stale)
    public = public_run_dict(repo.get(run.run_id))
    assert public["final_output"]["llm_calls"] == public["llm_calls"]
    assert len(public["llm_calls"]) == 2
    for key, expected in (
        ("llm_token_total", 23),
        ("llm_cost_units_total", 12),
        ("ai_cost_units_total", 12),
    ):
        assert public["final_output"][key] == public["metadata"][key] == expected


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_terminal_receipt_detaches_late_ledger_without_reopening(status):
    from app.application.agent_orchestrator.run_model_support import merge_llm_call

    original = LLMCall(call_id="physical", status=status, cost_units=2**84)
    late = LLMCall(call_id="physical", status=status, cost_units=2**84)
    ledger = {"status": "recorded", "usage_id": "entry", "usage_key": "key"}
    late.metadata.update(usage_ledger=ledger, wallet_debit={"value": 2**84})
    merged = merge_llm_call(original, late)
    assert merged.created_at == original.created_at and original.metadata == {}
    ledger.clear()
    late.metadata["wallet_debit"].clear()
    assert merged.metadata["usage_ledger"]["usage_id"] == "entry"
    assert merged.metadata["wallet_debit"]["value"] == 2**84
    assert merge_llm_call(merged, LLMCall(call_id="physical", status="running")) is merged
