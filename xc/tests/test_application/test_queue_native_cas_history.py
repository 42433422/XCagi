"""Native staged history cannot escape the original SQL state/lease CAS."""

import copy

import pytest
from sqlalchemy.exc import OperationalError

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_execution_models import ExecutionIdentityConflict
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.agent import AgentTaskExecutionRecord
from app.domain.task_lifecycle.control import SessionBook, remember
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def _claimed(sessions):
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessions)
    run = AgentRun(user_id="owner", message="original task", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    run.metadata["task_context"] = {"task_id": "task-a"}
    queue.enqueue(run)
    claim = queue.claim("original-worker", lease_seconds=600)
    assert claim is not None and claim.state == "running"
    return queue, run, claim


def test_cas_history_published_only_after_winning_sql_transaction(admission_sessions, monkeypatch):
    queue, run, claim = _claimed(admission_sessions)
    history_before = copy.deepcopy(queue.lifecycle(run.run_id))
    receipt_before = queue.get(run.run_id).to_dict()
    wrong_tenant = copy.deepcopy(run)
    wrong_tenant.metadata["runtime_context"]["tenant_id"] = "tenant-b"
    with pytest.raises(ExecutionIdentityConflict):
        queue.transition(run.run_id, "cancelled", expected_run=wrong_tenant)
    assert (
        queue.finish(run.run_id, "stale-worker", "completed", execution_count=claim.execution_count)
        is None
    )
    assert (
        queue.finish(
            run.run_id, "original-worker", "completed", execution_count=claim.execution_count + 1
        )
        is None
    )
    assert queue.lifecycle(run.run_id) == history_before
    assert queue.get(run.run_id).to_dict() == receipt_before

    original_put = SessionBook.put

    def fail_after_body_write(book, *args, **kwargs):
        original_put(book, *args, **kwargs)
        raise ValueError("injected rollback after staged receipt write")

    with monkeypatch.context() as fault:
        fault.setattr(SessionBook, "put", fail_after_body_write)
        with pytest.raises(ValueError, match="injected rollback"):
            queue.finish(
                run.run_id, "original-worker", "completed", execution_count=claim.execution_count
            )
    assert queue.lifecycle(run.run_id) == history_before
    assert queue.get(run.run_id).to_dict() == receipt_before

    finished = queue.finish(
        run.run_id, "original-worker", "completed", execution_count=claim.execution_count
    )
    assert finished is not None and finished.state == "succeeded"
    actual = queue.lifecycle(run.run_id)
    assert actual["history"][:-1] == history_before["history"]
    assert len(actual["history"]) == len(history_before["history"]) + 1
    last = actual["history"][-1]
    assert {k: last[k] for k in ("from", "to", "code", "actor")} == {
        "from": "running",
        "to": "succeeded",
        "code": "",
        "actor": "",
    }
    assert (
        queue.finish(
            run.run_id, "original-worker", "completed", execution_count=claim.execution_count
        )
        is None
    )
    assert queue.lifecycle(run.run_id) == actual


def test_postgres_nowait_lock_preserves_receipt(admission_sessions):
    queue, run, claim = _claimed(admission_sessions)
    with admission_sessions() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("specific PostgreSQL row-lock NOWAIT contract")
    history = queue.lifecycle(run.run_id)
    with queue.transaction() as db:
        row = (
            db.query(AgentTaskExecutionRecord).filter_by(run_id=run.run_id).with_for_update().one()
        )
        assert row.lease_owner == "original-worker"
        with pytest.raises(OperationalError) as error:
            queue.heartbeat(
                run.run_id,
                "original-worker",
                execution_count=claim.execution_count,
                lease_seconds=600,
            )
        assert error.value.orig.sqlstate == "55P03"
    assert queue.lifecycle(run.run_id) == history
    assert queue.heartbeat(
        run.run_id, "original-worker", execution_count=claim.execution_count, lease_seconds=600
    )
    assert queue.lifecycle(run.run_id) == history


def test_remember_preserves_original_list_and_invalid_history_type():
    history = []
    body = {"history": history}
    remember(body, at="now", source="running", target="succeeded", code="", actor="")
    assert body["history"] is history
    assert history == [{"at": "now", "from": "running", "to": "succeeded", "code": "", "actor": ""}]
    with pytest.raises(AttributeError):
        remember(
            {"history": None}, at="now", source="running", target="failed", code="error", actor=""
        )
