from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application import support_employee_origin as origin

PUBLIC = origin.PUBLIC_SUPPORT_QUERIES["employee_install"]
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    factory = sessionmaker(bind=create_engine(f"sqlite:///{tmp_path}/origin.sqlite"))
    repo = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=True)
    context = {"owner": "1", "tenant": "2", "authorization_sha256": "a" * 64}
    monkeypatch.setattr(
        origin, "_authorized_request", lambda request, ctx: ctx if ctx == context else None
    )
    monkeypatch.setattr(origin, "_scope", lambda ctx: ctx if ctx == context else None)
    monkeypatch.setattr(origin, "_repo", lambda: repo)
    return context, repo, factory


def test_actual_intake_handoff_and_sql_reopen(ledger, monkeypatch):
    context, repo, factory = ledger
    event = str(uuid4())
    admitted = origin.admit_support_employee_origin(
        None, context, received_event=event, message="synthetic question"
    )
    assert admitted.state == "admitted"
    assert (
        origin.admit_support_employee_origin(
            None, context, received_event=event, message="synthetic question"
        ).state
        == "duplicate"
    )
    assert (
        origin.read_verified_support_origin(
            context,
            origin_run_id=admitted.run_id,
            correlation_id=admitted.correlation_id,
            query="synthetic question",
        )
        is None
    )
    admitted = origin.bind_current_support_query(admitted, context, PUBLIC)
    assert admitted is not None
    assert origin.settle_support_employee_origin(
        admitted,
        context,
        {
            "action": "reply",
            "intent": "support",
            "handoff": True,
            "reply": "private body not stored",
            "employee_id": "forged",
        },
    )["handoff"]
    monkeypatch.setattr(
        origin,
        "_repo",
        lambda: SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=True),
    )
    proof = origin.read_verified_support_origin(
        context, origin_run_id=admitted.run_id, correlation_id=admitted.correlation_id, query=PUBLIC
    )
    assert proof["recipient_employee_id"] == origin.ROLE
    run = repo.get(admitted.run_id)
    assert "synthetic question" not in repr(run) and "private body" not in repr(run)
    assert not run.steps and not run.tool_calls
    assert (
        origin.settle_support_employee_origin(
            admitted, context, {"action": "reply", "intent": "support", "handoff": True}
        )
        is None
    )
    assert (
        origin.read_verified_support_origin(
            context,
            origin_run_id=admitted.run_id,
            correlation_id=admitted.correlation_id,
            query="wrong",
        )
        is None
    )


@pytest.mark.parametrize(
    "actual",
    [
        None,
        {"action": "skip", "intent": "support", "handoff": True},
        {"action": "reply", "intent": "chat", "handoff": True},
        {"action": "reply", "intent": "support", "handoff": "true"},
    ],
)
def test_no_handoff_no_learning(ledger, actual):
    context, repo, _ = ledger
    admitted = origin.admit_support_employee_origin(
        None, context, received_event=str(uuid4()), message="synthetic"
    )
    assert admitted.state == "admitted"
    admitted = origin.bind_current_support_query(admitted, context, PUBLIC)
    assert admitted is not None
    assert origin.settle_support_employee_origin(admitted, context, actual) is not None
    assert (
        origin.read_verified_support_origin(
            context,
            origin_run_id=admitted.run_id,
            correlation_id=admitted.correlation_id,
            query=PUBLIC,
        )
        is None
    )


def test_wrong_authority_and_changed_event_content_fail_closed(ledger):
    context, _, _ = ledger
    event = str(uuid4())
    admitted = origin.admit_support_employee_origin(
        None, context, received_event=event, message="synthetic"
    )
    assert admitted.state == "admitted"
    assert (
        origin.admit_support_employee_origin(
            None, context, received_event=event, message="changed"
        ).state
        == "conflict"
    )
    assert (
        origin.settle_support_employee_origin(
            admitted,
            {**context, "owner": "other"},
            {"action": "reply", "intent": "support", "handoff": True},
        )
        is None
    )
    assert (
        origin.admit_support_employee_origin(
            None, {}, received_event=event, message="synthetic"
        ).state
        == "unavailable"
    )


def test_request_revalidation_rejects_other_valid_session(monkeypatch):
    from app.application import desktop_admin_gate
    from app.application.agent_orchestrator import runtime_context
    from app.infrastructure.auth import client_shell_session, dependencies

    current = {
        "user_id": "1",
        "actor_id": "1",
        "tenant_id": "2",
        "_actor_authorization": {"session_row_id": 21},
        "_local_admin_request": True,
    }
    monkeypatch.setattr(client_shell_session, "client_shell_from_request", lambda req: "admin")
    monkeypatch.setattr(dependencies, "session_id_from_request", lambda req: "synthetic-session")
    monkeypatch.setattr(desktop_admin_gate, "verified_local_admin", lambda session: True)
    monkeypatch.setattr(runtime_context, "request_runtime_context", lambda req: dict(current))
    monkeypatch.setattr(origin, "_scope", lambda ctx: {"ok": True})
    assert origin._authorized_request(None, current) == {"ok": True}
    assert (
        origin._authorized_request(
            None, {**current, "_actor_authorization": {"session_row_id": 22}}
        )
        is None
    )


def test_current_origin_read_is_admission_only_and_not_replayable_after_settlement(ledger):
    context, repo, _ = ledger
    admitted = origin.admit_support_employee_origin(
        None, context, received_event=str(uuid4()), message="synthetic"
    )
    assert admitted.state == "admitted"
    kw = {"origin_run_id": admitted.run_id, "correlation_id": admitted.correlation_id, "query": PUBLIC}
    assert origin.read_current_support_origin(context, **kw) is None
    admitted = origin.bind_current_support_query(admitted, context, PUBLIC)
    assert admitted is not None
    proof = origin.read_current_support_origin(context, **kw)
    assert proof["admitted"] is True and proof["state"] == "running"
    assert proof["recipient_employee_id"] == origin.ROLE
    assert "verified" not in proof and "result" not in proof
    assert origin.read_verified_support_origin(context, **kw) is None
    assert origin.read_current_support_origin(context, **{**kw, "query": "changed"}) is None
    assert origin.read_current_support_origin(context, **{**kw, "correlation_id": "b" * 64}) is None
    assert origin.read_current_support_origin({**context, "tenant": "other"}, **kw) is None
    assert origin.settle_support_employee_origin(
        admitted, context, {"action": "reply", "intent": "support", "handoff": True}
    )
    assert origin.read_current_support_origin(context, **kw) is None
    assert origin.read_verified_support_origin(context, **kw)["verified"] is True


def test_stale_running_origin_is_not_current(ledger):
    import copy
    from datetime import UTC, datetime, timedelta

    context, repo, _ = ledger
    admitted = origin.admit_support_employee_origin(
        None, context, received_event=str(uuid4()), message="synthetic"
    )
    admitted = origin.bind_current_support_query(admitted, context, PUBLIC)
    assert admitted is not None
    old = repo.get(admitted.run_id)
    stale = copy.deepcopy(old)
    stale.created_at = (datetime.now(UTC) - timedelta(minutes=11)).isoformat()

    # SQL preserves canonical created_at. Isolate the read-back date negative
    # by changing only the returned observation, not the production record.
    class StaleRead:
        def get(self, run_id):
            return stale

    from unittest.mock import patch

    with patch.object(origin, "_repo", return_value=StaleRead()):
        assert (
            origin.read_current_support_origin(
                context,
                origin_run_id=admitted.run_id,
                correlation_id=admitted.correlation_id,
                query=PUBLIC,
            )
            is None
        )


def test_projection_only_exact_and_one_time_original_digest_preserved(ledger):
    context, repo, _ = ledger
    raw = "synthetic private customer text"
    admitted = origin.admit_support_employee_origin(
        None, context, received_event=str(uuid4()), message=raw
    )
    assert admitted.state == "admitted"
    assert origin.bind_current_support_query(admitted, context, raw) is None
    assert origin.bind_current_support_query(admitted, context, PUBLIC + " ") is None
    assert (
        origin.bind_current_support_query(admitted, {**context, "tenant": "other"}, PUBLIC) is None
    )
    original = repo.get(admitted.run_id).metadata["support_origin"].copy()
    bound = origin.bind_current_support_query(admitted, context, PUBLIC)
    assert bound is not None
    assert origin.bind_current_support_query(admitted, context, PUBLIC) is not None
    assert (
        origin.bind_current_support_query(bound, context, origin.PUBLIC_SUPPORT_QUERIES["download"])
        is None
    )
    stored = repo.get(admitted.run_id)
    assert stored.metadata["support_origin"] == {
        **original,
        "public_query_sha256": origin._canonical(PUBLIC),
    }
    assert sum(e.event_type == origin._BIND_EVENT for e in stored.events) == 1
    kw = {"origin_run_id": bound.run_id, "correlation_id": bound.correlation_id}
    assert origin.read_current_support_origin(context, **kw, query=raw) is None
    assert origin.read_current_support_origin(context, **kw, query=PUBLIC)["admitted"] is True
    # Old pre-bind snapshot cannot bypass the one-time CAS or settle it.
    assert (
        origin.settle_support_employee_origin(
            admitted, context, {"action": "reply", "intent": "support", "handoff": True}
        )
        is None
    )
    assert origin.settle_support_employee_origin(
        bound, context, {"action": "reply", "intent": "support", "handoff": True}
    )
    assert origin.read_verified_support_origin(context, **kw, query=raw) is None
    assert origin.read_verified_support_origin(context, **kw, query=PUBLIC)["verified"] is True
    assert origin.bind_current_support_query(bound, context, PUBLIC) is None
