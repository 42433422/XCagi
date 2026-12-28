"""Worker receipts and timed-child recovery tests split from the dispatcher suite."""

from __future__ import annotations

from functools import partial

import pytest

from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from tests.fixtures import dispatcher_scenarios as scenarios
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture
def actor(trusted_actor):
    return trusted_actor()


_queued_run = partial(scenarios.queued_run, include_keyword=True)


@pytest.mark.parametrize("open_effect", [False, True])
@pytest.mark.parametrize("fault", [AssertionError, TimeoutError])
def test_worker_assertion_persists_matching_run_task_and_queue(monkeypatch, actor, open_effect, fault):
    scenarios.check_worker_failure(_queued_run, monkeypatch, actor, open_effect, fault)


@scenarios.worker_yield_cases()
def test_worker_yield_preserves_unfinished_receipts(actor, status, tool, output, expected):
    scenarios.check_worker_yield_preserves_unfinished_receipts(_queued_run, actor, status, tool, output, expected)


@scenarios.accepted_wait_cases()
def test_real_step_preserves_accepted_wait_without_inventing_unknown(actor, state):
    scenarios.check_real_step_preserves_accepted_wait_without_inventing_unknown(_queued_run, actor, state)


@scenarios.xiaox_queue_cases()
def test_xiaox_queue_outcome_preserves_receipt_state(receipt, expected):
    scenarios.check_xiaox_queue_outcome_preserves_receipt_state(receipt, expected)


def test_restart_retains_measured_child_time_and_reserves_unconfirmed_lease_tail(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    scenarios.check_restart_retains_measured_child_time_and_reserves_unconfirmed_lease_tail(trusted_actor, monkeypatch, tmp_path, admission_sessions, request)


def test_unrelated_live_worker_cannot_supply_child_time_authority(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    scenarios.check_unrelated_live_worker_cannot_supply_child_time_authority(_queued_run, trusted_actor, monkeypatch, tmp_path, admission_sessions, request)


def test_parent_time_fold_retries_a_child_finish_between_snapshot_and_queue_read(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    scenarios.check_parent_time_fold_retries_a_child_finish_between_snapshot_and_queue_read(trusted_actor, monkeypatch, tmp_path, admission_sessions, request)


@pytest.mark.parametrize("old_evidence", ["started_attempt", "completed_call"])
def test_used_legacy_child_without_intervals_cannot_refill_or_double_charge_parent(
    trusted_actor, monkeypatch, tmp_path, old_evidence, admission_sessions, request
):
    def complete_call(setup, child, clock):
        def dispatch(tool, action, params):
            clock[0] += 5.0
            return {"success": True, "data": [{"unit_name": params["keyword"]}]}

        from app.application.agent_orchestrator import verification_readback

        monkeypatch.setattr(
            verification_readback,
            "verify_independent_result",
            lambda **_kwargs: {
                "status": "verified",
                "code": "result_verified",
                "checks": [
                    {
                        "check_id": "business_read",
                        "status": "passed",
                        "source": "business_db",
                        "evidence": {"scope": "independent_read"},
                    }
                ],
            },
        )
        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
        )
        completed = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
        assert completed.status == "completed", completed.to_dict()
        assert completed.tool_calls[0].status == "completed"
        assert completed.tool_calls[0].metadata["verification"]["status"] == "verified"

    scenarios.check_legacy_child_time(
        trusted_actor, monkeypatch, tmp_path, old_evidence, admission_sessions, request, complete_call
    )


@pytest.mark.parametrize("uncertain_effect", [False, True])
def test_pending_debit_refund_reconciliation_preserves_original_key(
    admission_sessions, monkeypatch, uncertain_effect
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_usage import (
        RunUsageLedger,
        reconcile_pending_tool_refunds,
    )

    repository = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    run = AgentRun(user_id="refund-owner", message="refund recovery", status="failed")
    call = ToolCall(
        step_id="step",
        node_id="node",
        tool_id="business_db",
        action="read",
        status="failed",
        cost_units=2,
        error="tool failed",
        output={"success": False, "outcome_unknown": uncertain_effect},
    )
    key = f"{run.run_id}:{call.call_id}:tool_call"
    call.metadata["usage_ledger"] = {"status": "recorded", "usage_key": key}
    call.metadata["wallet_refund"] = {"status": "debit_pending"}
    run.tool_calls.append(call)
    run.metadata["tool_usage_refund_status"] = "debit_pending"
    RunUsageLedger.append_llm_summary_to_final_output(run)
    assert run.final_output["tool_usage_refund_status"] == "debit_pending"
    assert run.final_output["tool_usage_refund_count"] == 0
    repository.save(run)

    requests = []

    def refund(**kwargs):
        requests.append(kwargs["refund_key"])
        return {"refund": {"status": "refunded", "cost_units": 2}}

    monkeypatch.setattr("app.infrastructure.billing.model_usage.refund_tool_usage", refund)
    cursor = {}
    changed = reconcile_pending_tool_refunds(
        repository=repository, cursor=cursor, stopped=lambda: False
    )
    assert changed == (0 if uncertain_effect else 1)
    assert requests == ([] if uncertain_effect else [f"{key}:refund"])
    saved = repository.get(run.run_id)
    assert saved is not None
    assert saved.status == "failed"
    assert saved.tool_calls[0].metadata["wallet_refund"]["status"] == (
        "debit_pending" if uncertain_effect else "refunded"
    )
    assert reconcile_pending_tool_refunds(
        repository=repository, cursor=cursor, stopped=lambda: False
    ) == 0
    assert requests == ([] if uncertain_effect else [f"{key}:refund"])
    if not uncertain_effect:
        assert saved.final_output["tool_usage_refund_count"] == 1
        assert saved.final_output["tool_usage_refund_cost_units_total"] == 2
