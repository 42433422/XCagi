"""Exercise planning, dispatch, management handoff and original-ticket recovery locally."""

import json
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from modstore_server import (
    brief_escalation as escalation,
    employee_autonomy_service as service,
    employee_collab_reporter as reporter,
    employee_orchestrator as orchestrator,
    models,
    task_router as router,
)
from modstore_server.models import PendingBriefTask as Brief


@pytest.fixture
def local(monkeypatch):
    engine = create_engine("sqlite://")
    Brief.__table__.create(engine)
    sf = sessionmaker(bind=engine)
    for module in (service, models):
        monkeypatch.setattr(module, "get_session_factory", lambda: sf)
    monkeypatch.setattr(service, "_resolve_actor_user_id", lambda *a, **kw: 1)
    monkeypatch.setattr(service, "_publish_event", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrator, "_resolve_uid", lambda uid: 1)
    monkeypatch.setattr(orchestrator, "_record_dispatch_metric", lambda **kw: None)
    profiles = [{"id": s, "name": s} for s in "ab"]
    monkeypatch.setattr(router, "_load_all_employee_profiles", lambda: profiles)
    reports = []
    monkeypatch.setattr(reporter, "_dept_for_employee", lambda owner: "ops")
    monkeypatch.setattr(reporter, "_post_report", lambda **kw: reports.append(kw) or {"ok": True})
    yield sf, reports
    engine.dispose()


def enqueue():
    return service.enqueue_daily_brief_todos(
        owner_employee_id="deploy-release-officer",
        source_ref="nightly:123:1:build_blocked",
        payload={"ref": "123:1", "state": "build_blocked"},
        todo_markdown="核查构建",
    )


@pytest.mark.parametrize("legacy", [True, False])
def test_repeated_role_steps_and_dependencies(local, monkeypatch, legacy):
    calls = []

    def execute(actor, task, data, **kwargs):
        calls.append((actor, task, list(data.get("upstream_results", {}))))
        return {"ok": True}

    monkeypatch.setattr("modstore_server.employee_executor.execute_employee_task", execute)
    plan = [
        dict(employee_id="a", task_brief="inspect"),
        dict(employee_id="b", task_brief="review", depends_on=["a" if legacy else "one"]),
        dict(employee_id="a", task_brief="verify", depends_on=["b","a"] if legacy else ["two","one"]),
    ]
    if not legacy:
        for step, key in zip(plan, ("one", "two", "three")):
            step["step_id"] = key
    monkeypatch.setattr(router, "_call_llm", lambda *a, **kw: json.dumps(plan))
    result = router.route_and_dispatch("inspect")
    assert result["ok"] and len(result["results"]) == 3
    keys = [r["step_id"] for r in result["results"]]
    assert len(set(keys)) == 3
    assert calls == [
        ("a", "inspect", []), ("b", "review", [keys[0]]), ("a", "verify", [keys[1], keys[0]]),
    ]


@pytest.mark.parametrize("plan", [
    [dict(employee_id="a", depends_on=["missing"])],
    [dict(employee_id=s, step_id="same") for s in "ab"],
    [dict(employee_id="a", task_brief="repeat")] * 2,
    [dict(employee_id="a", depends_on=["b"]), dict(employee_id="b", depends_on=["a"])],
    [dict(employee_id="a"), dict(employee_id="b", priority="bad")],
])
def test_rejected_graph_is_handed_off_once(local, monkeypatch, plan):
    sf, reports = local
    monkeypatch.setattr(router, "_call_llm", lambda *a, **kw: json.dumps(plan))
    monkeypatch.setattr(
        "modstore_server.employee_executor.execute_employee_task",
        lambda *a, **kw: pytest.fail("unexpected execution"),
    )
    assert enqueue()["created"] == 1
    assert service.dispatch_pending_brief_tasks()["failed"] == 1
    assert enqueue()["skipped"] == 1
    assert service.dispatch_pending_brief_tasks()["processed"] == 0
    with sf() as db:
        row = db.query(Brief).one()
        handoff = escalation.read_handoff(row)
        assert handoff["requires_reconciliation"] is False
        assert handoff["requires_approval"] is True
        assert handoff["employee_id"] == "top-architect"
        assert row.completed_at is None and row.error
    assert len(reports) == 1 and reports[0]["payload_extra"]["management_handoff"] == handoff


def test_uncertain_execution_never_replayed(local, monkeypatch):
    sf, _ = local
    calls = []

    def timeout(*args, **kwargs):
        calls.append(args[0])
        raise TimeoutError("unknown")

    monkeypatch.setattr("modstore_server.employee_executor.execute_employee_task", timeout)
    plan = [dict(employee_id="a", task_brief=x) for x in ("first", "next")]
    monkeypatch.setattr(router, "_call_llm", lambda *a, **kw: json.dumps(plan))
    enqueue()
    service.dispatch_pending_brief_tasks()
    service.dispatch_pending_brief_tasks()
    assert calls == ["a"]
    with sf() as db:
        row = db.query(Brief).one()
        assert escalation.read_handoff(row)["requires_reconciliation"] is True
        assert not escalation.recover_rejected_brief(db, Brief, row.id)


def test_human_takeover(local, monkeypatch):
    sf, _ = local

    def takeover(*args, **kwargs):
        with sf() as db:
            db.query(Brief).one().status = "cancelled"
            db.commit()
        raise TimeoutError()

    monkeypatch.setattr(router, "route_and_dispatch", takeover)
    enqueue()
    service.dispatch_pending_brief_tasks()
    with sf() as db:
        assert db.query(Brief).one().status == "cancelled"


@pytest.mark.parametrize("change", ["", "status", "run", "payload", "result", "brief"])
def test_recover_legacy_original_only(local, change):
    sf, _ = local
    enqueue()
    with sf() as db:
        row = db.query(Brief).one()
        row.status = "failed"
        row.error = "duplicate employee_id in subtask graph"
        row.dispatched_result_json = json.dumps(
            {"ok": False, "error": row.error, "results": [], "handoff_chain": []}
        )
        edits = dict(status=("status", "cancelled"), run=("dispatched_run_id", "claimed"),
                     payload=("payload_json", "{}"), result=("dispatched_result_json", "{}"),
                     brief=("task_brief", "changed"))
        if change:
            setattr(row, *edits[change])
        db.commit()
        assert escalation.recover_rejected_brief(db, Brief, row.id) is (not change)
        db.commit()
        assert not escalation.recover_rejected_brief(db, Brief, row.id)
        assert bool(escalation.read_handoff(row)) is (not change)


def test_claim_losing_stale_snapshot_never_wins(local):
    from datetime import datetime, timezone

    sf, _ = local
    enqueue()
    with sf() as first, sf() as second:
        winner = first.query(Brief).one()
        stale = second.query(Brief).one()
        assert escalation.claim(first, Brief, winner, datetime.now(timezone.utc))
        first.commit()
        assert not escalation.claim(second, Brief, stale, datetime.now(timezone.utc))


def test_handoff_tampering_and_claim_fail_closed(local, monkeypatch):
    sf, _ = local
    monkeypatch.setattr(
        router, "route_and_dispatch", lambda *a, **kw: {"ok": False, "error": "timeout"}
    )
    enqueue()
    service.dispatch_pending_brief_tasks()
    with sf() as db:
        row = db.query(Brief).one()
        assert escalation.read_handoff(row)["requires_reconciliation"]
        row.dispatched_run_id = "new-owner"
        assert escalation.read_handoff(row) is None
        row.dispatched_run_id = ""
        receipt = json.loads(row.dispatched_result_json)
        receipt["management_handoff"]["requires_reconciliation"] = False
        row.dispatched_result_json = json.dumps(receipt)
        assert escalation.read_handoff(row) is None


def test_unrelated_failing_brief_not_sent_to_architect(local, monkeypatch):
    sf, _ = local
    monkeypatch.setattr(
        router, "route_and_dispatch", lambda *a, **kw: {"ok": False, "error": "timeout"}
    )
    service.enqueue_daily_brief_todos(
        owner_employee_id="daily-orchestrator",
        source_ref="weekly",
        todo_markdown="check",
    )
    service.dispatch_pending_brief_tasks()
    with sf() as db:
        row = db.query(Brief).one()
        assert row.status == "failed" and escalation.read_handoff(row) is None


@pytest.mark.parametrize("receipt", [
    {}, {"ok": True, "status": "queued"}, {"ok": True, "result": {"accepted": True}},
    {"status": "waiting_approval"}, {"result": {"outputs": [{"requires_reconciliation": True}]}},
])
def test_pending_is_not_completion(receipt):
    assert orchestrator._evaluate_execution_success(receipt)[0] is False
