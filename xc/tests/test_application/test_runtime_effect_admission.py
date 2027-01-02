"""Original MCP admission, immutable receipts and generation-bound loop stops."""
import pytest

from app.db.models.purchase_unit import PurchaseUnit
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.lifecycle import settled_loop_effects
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_task_complexity_runtime import _customer_arguments
from tests.test_application.test_task_complexity_runtime import setup_factory as setup_factory


@pytest.mark.parametrize("action", ["query", "create"])
def test_original_call_has_one_observation_and_no_duplicate_write(setup_factory, monkeypatch, action):
    from app.application.agent_orchestrator import result_verification

    setup = setup_factory(inventory_kind="read" if action == "query" else "write")
    params = {"unit_name" if action == "create" else "keyword": "offline-sample"}
    with tenant_scope(setup.actor.tenant_id), setup.actor.factory.begin() as db:
        if action == "query":
            db.add(PurchaseUnit(unit_name="offline-sample", tenant_id=setup.actor.tenant_id))
    observations = []
    evaluate = result_verification._evaluate

    def count(run, step, call, *args):
        observations.append((run.run_id, call.call_id))
        return evaluate(run, step, call, *args)

    monkeypatch.setattr(result_verification, "_evaluate", count)
    args = _customer_arguments(setup, action, params=params)
    first = setup.invoke("execute_action", args)
    repeat = setup.invoke("execute_action", {**args, "call_id": "again"} if action == "create" else args)
    assert first["verified"] and repeat["verified"] and repeat["run_id"] == first["run_id"]
    assert len(observations) == 1 and observations[0][0] == first["run_id"]
    with tenant_scope(setup.actor.tenant_id), setup.actor.factory.begin() as db:
        assert db.query(PurchaseUnit).filter_by(unit_name="offline-sample").count() == 1


def test_generated_id_does_not_prove_dispatch_or_settle_an_inflight_call():
    attempt = {"generation": 1, "host_attempt": 1}
    stop = {**attempt, "reason": "tool_loop_detected", "observations": 6, "admissions": 0}
    meta = {"calls": {}, "runtime_attempt": attempt, "tool_call_limit": stop,
            "tool_observation_history": [{"action": {"call_id": "proposed"}}]}
    assert settled_loop_effects(meta) == "not_started"
    meta["calls"]["proposed"] = {"state": "running"}
    assert settled_loop_effects(meta) is None
    stop["admissions"] = 1
    assert settled_loop_effects(meta) is None
