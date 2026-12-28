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
    import copy
    import json

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.verification_budget import (
        record_runtime_time,
        runtime_time_remaining,
    )
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions, runtime_config={}
    )
    scenarios._assert_time_ledger_dialect(setup, request)
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(
            runtime_config={"max_active_seconds": 40.0}, active_seconds=7.0
        ),
    )
    child = scenarios._admit_deferred_timed_child(setup, monkeypatch)
    if old_evidence == "started_attempt":
        queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
        scenarios._start_original_timed_attempt(
            setup.store.repository, queue, child, owner="pre-upgrade-worker"
        )
    else:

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
    before = setup.store.repository.get(child.run_id)
    calls = [call.to_dict() for call in before.tool_calls]
    assert before.metadata["execution"]["active_time"]["segments"]
    assert setup.store.get(setup.run.run_id).metadata["active_seconds"] == 7.0
    with setup.store.repository.transaction() as db:
        row = db.get(AgentRunRecord, child.run_id)
        payload = json.loads(row.payload_json)
        payload["metadata"]["execution"].pop("active_time")
        row.payload_json = json.dumps(payload, ensure_ascii=False)
    reopened = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    store = XiaoxBindingStore(reopened)
    settled = store.reconcile_active_time(setup.run.run_id)
    accounting = settled.metadata["active_budget"]
    assert settled.metadata["active_seconds"] == accounting["initial_seconds"] == 7.0
    assert accounting["measured"] == []
    assert accounting["legacy_unresolved"] == {
        child.run_id: {"reason": "missing_execution_intervals", "parent_call_id": "deferred-read"}
    }
    assert accounting["legacy_reserved_seconds"] == 23.0
    assert settled.metadata["active_reserved_seconds"] == 23.0
    assert runtime_time_remaining(settled.run, settled.metadata) == 0.0
    assert runtime_time_remaining(settled.run, settled.metadata, verification=True) == 10.0
    with pytest.raises(XiaoxBindingError) as error:
        store.check_current(setup.run.run_id)
    assert error.value.code == "time_reconciliation_required"
    assert [call.to_dict() for call in reopened.get(child.run_id).tool_calls] == calls
    changed = copy.deepcopy(settled.run)
    changed.metadata["xiaox_runtime"]["active_budget"]["legacy_unresolved"] = {}
    changed.metadata["xiaox_runtime"]["active_budget"]["legacy_reserved_seconds"] = 0.0
    with pytest.raises(ValueError):
        reopened.save(changed)
    clock[0] += 20.0
    started = clock[0]
    clock[0] += 4.0
    store.update(
        setup.run.run_id, lambda _run, metadata: record_runtime_time(metadata, started, clock[0])
    )
    again = store.reconcile_active_time(setup.run.run_id)
    assert again.metadata["active_seconds"] == 11.0
    assert again.metadata["active_budget"]["initial_seconds"] == 7.0
    assert again.metadata["active_budget"]["legacy_reserved_seconds"] == 23.0
    assert runtime_time_remaining(again.run, again.metadata, verification=True) == 6.0
    assert [call.to_dict() for call in reopened.get(child.run_id).tool_calls] == calls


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
