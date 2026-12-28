"""The same durable queue model is returned by single and batch SQL reads."""

from dataclasses import fields
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import sessionmaker
from xcagi_core import QUEUE_RECORD_FIELDS

from app.application.agent_orchestrator.task_execution_models import (
    AgentTaskExecution,
    projected_execution_records,
    record_to_execution,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
    _queue_record_projection,
)
from app.db.models.agent import AgentTaskExecutionRecord


def _record(**overrides):
    return {
        "run_id": "run",
        "task_id": "task",
        "user_id": "owner",
        "tenant_id": "tenant",
        "state": "claimed",
        "priority": 0,
        "available_at": "now",
        "lease_owner": "worker",
        "lease_expires_at": "then",
        "heartbeat_at": "now",
        "execution_count": 1,
        "recovery_count": 0,
        "requested_by": None,
        "last_error_code": None,
        "created_at": "created",
        "updated_at": "updated",
        "finished_at": None,
    } | overrides


def test_queue_native_layout_is_the_model_constructor_and_dialect_projection():
    assert tuple(field.name for field in fields(AgentTaskExecution)) == QUEUE_RECORD_FIELDS
    query = _queue_record_projection()
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        sql = str(query.compile(dialect=dialect))
        assert "result_notice_pending" not in sql
        assert "agent_task_executions.run_id IN" in sql


@pytest.mark.parametrize(
    "priority,count,state",
    [
        (None, None, " COMPLETED "),
        (0, 0, "claimed"),
        ("-3", "2", "outcome_unknown"),
        (10**100, -3, "未知"),
    ],
)
def test_single_and_batch_project_same_legacy_values(priority, count, state):
    raw = _record(priority=priority, execution_count=count, state=state)
    original = SimpleNamespace(**raw)
    result = record_to_execution(original)
    projected = projected_execution_records([tuple(raw[key] for key in QUEUE_RECORD_FIELDS)])
    assert projected == {"run": result}
    assert result.priority == (100 if priority is None else int(priority))
    assert result.execution_count == int(count or 0)
    assert result.requested_by == ""
    assert vars(original) == raw


def test_sql_batch_reads_same_original_rows_without_mutation(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue.db'}")
    sessions = sessionmaker(bind=engine)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessions)
    queue._ensure_schema()
    with sessions.begin() as db:
        db.add_all(
            [
                AgentTaskExecutionRecord(
                    **_record(run_id="a", tenant_id="first"), result_notice_pending=True
                ),
                AgentTaskExecutionRecord(
                    **_record(run_id="b", tenant_id="second", state="queued", lease_owner=None)
                ),
            ]
        )
    found = queue.list_for_run_ids(["b", "a", "b", "", "missing"])
    assert found == {"a": queue.get("a"), "b": queue.get("b")}
    assert found["a"].tenant_id == "first" and found["b"].tenant_id == "second"
    assert found["a"].state == "running" and found["a"].priority == 0
    assert queue.list_for_run_ids([]) == {} and queue.list_for_run_ids(["missing"]) == {}
    # Same cached statement, different IDs, fresh database observation.
    assert queue.list_for_run_ids(["b"]) == {"b": found["b"]}
    with sessions.begin() as db:
        db.get(AgentTaskExecutionRecord, "b").state = "completed"
    assert queue.list_for_run_ids(["b"])["b"].state == "succeeded"
    with sessions() as db:
        assert db.get(AgentTaskExecutionRecord, "a").state == "claimed"
        assert db.get(AgentTaskExecutionRecord, "a").result_notice_pending is True
        assert db.get(AgentTaskExecutionRecord, "b").lease_owner is None
    engine.dispose()
