from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
from app.application.agent_orchestrator.resume_transaction import unresolved_effects
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import (
    AgentTaskExecution,
    can_park_unclaimed_execution,
)
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
    SQLAlchemyTaskExecutionRepository,
)
from app.domain.task_lifecycle.control import SessionBook
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_plan_revision_storage import _failed_run, _proposal


@pytest.mark.parametrize("claim", [
    {"state": "claimed"}, {"state": "running"}, {"lease_owner": "worker"},
    {"lease_expires_at": "2000-01-01T00:00:00Z"},
])
def test_parking_defers_even_partial_or_expired_claim_to_recovery(claim):
    row = AgentTaskExecution("run", "task", "user")
    assert can_park_unclaimed_execution(row)
    assert not can_park_unclaimed_execution(AgentTaskExecution("run", "task", "user", **claim))


@pytest.fixture(params=["memory", "sql"], name="queue")
def lifecycle_queue(request, tmp_path):
    if request.param == "memory":
        yield InMemoryTaskExecutionRepository(approval_timeout_seconds=1)
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'lifecycle.db'}")
    repository = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=engine), approval_timeout_seconds=1
    )
    yield repository
    engine.dispose()


def _claimed(queue, message, owner="worker", *, lease_seconds=30, **enqueue):
    run = AgentRun(user_id="owner", message=message, status="queued")
    queue.enqueue(run, **enqueue)
    claim = queue.claim(owner, lease_seconds=lease_seconds)
    assert claim is not None
    return run, claim


def _finish(queue, run, claim, owner, state, *, error_code=""):
    return queue.finish(
        run.run_id, owner, state, execution_count=claim.execution_count, error_code=error_code
    )


def _mark_effect(queue, run, claim, owner, effect):
    return queue.mark_open_effect(
        run.run_id, effect, owner_id=owner, execution_count=claim.execution_count
    )


@pytest.mark.parametrize(
    "state,repeated",
    [
        ("running", "running"),
        ("running", "claimed"),
        ("waiting_approval", "waiting_approval"),
        ("waiting_input", "waiting_input"),
        ("waiting_auth", "waiting_auth"),
        ("paused", "paused"),
        ("blocked", "blocked"),
        ("unknown", "outcome_unknown"),
        ("succeeded", "completed"),
        ("failed", "failed"),
        ("timed_out", "timed_out"),
        ("cancelled", "cancelled"),
    ],
)
def test_repeated_queue_state_preserves_lease_receipts_and_history(
    queue, state, repeated
):
    run, claimed = _claimed(queue, "repeat the original observation")
    if state in {"running", "unknown"}:
        assert _mark_effect(queue, run, claimed, "worker", "original-effect")
    if state != "running":
        assert (
            _finish(queue, run, claimed, "worker", state, error_code="permission_denied")
            is not None
        )
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    repeated_row = queue.transition(run.run_id, repeated, error_code="timeout")
    assert repeated_row is not None and repeated_row.to_dict() == before
    assert queue.lifecycle(run.run_id) == history
    if state == "running":
        assert queue.heartbeat(
            run.run_id, "worker", execution_count=claimed.execution_count, lease_seconds=30
        )


def test_normalized_retry_waits_for_its_persisted_deadline(queue):
    run, first = _claimed(queue, "retry temporary failure")

    retry = _finish(queue, run, first, "worker", " FAILED ", error_code="timeout")
    assert retry is not None and retry.state == "queued"
    stored = queue.get(run.run_id)
    assert stored is not None and stored.available_at == retry.available_at
    assert datetime.fromisoformat(stored.available_at) > datetime.fromisoformat(stored.updated_at)
    assert queue.claim("next-worker", lease_seconds=30, now=stored.updated_at) is None
    second = queue.claim("next-worker", lease_seconds=30, now=stored.available_at)
    assert second is not None and second.execution_count == first.execution_count + 1


def _freeze_lease_clock(monkeypatch, at):
    from app.application.agent_orchestrator import task_execution_repository as memory
    from app.application.agent_orchestrator import task_execution_sql_repository as sql

    for module in (memory, sql):
        monkeypatch.setattr(module, "utc_now_iso", lambda: at)


def test_same_state_finish_still_requires_current_unexpired_owner(queue, monkeypatch):
    run, claimed = _claimed(queue, "no-op cannot bypass worker authority")
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    for owner, generation in [("stale-worker", claimed.execution_count), ("worker", 99)]:
        assert queue.finish(run.run_id, owner, "claimed", execution_count=generation) is None
    unchanged = _finish(queue, run, claimed, "worker", "claimed", error_code="timeout")
    assert unchanged is not None and unchanged.to_dict() == before
    expired = (datetime.fromisoformat(claimed.lease_expires_at) + timedelta(seconds=1)).isoformat()
    _freeze_lease_clock(monkeypatch, expired)
    assert _finish(queue, run, claimed, "worker", "running") is None
    assert queue.get(run.run_id).to_dict() == before
    assert queue.lifecycle(run.run_id) == history


@pytest.mark.parametrize("initial", [False, True])
def test_repeated_approval_request_keeps_original_approver_and_deadline(queue, initial):
    run = AgentRun(user_id="owner", message="one approval request", status="queued")
    if initial:
        assert queue.enqueue_waiting_approval(run, approver="original-approver").state == "waiting_approval"
        assert [e["code"] for e in queue.lifecycle(run.run_id)["history"]] == ["task_enqueued", "approval_required"]
    else:
        queue.enqueue(run)
        assert queue.request_approval(run.run_id, "original-approver") is not None
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    repeated = queue.request_approval(run.run_id, "replacement-approver")
    assert repeated is not None and repeated.to_dict() == before
    replay = queue.enqueue_waiting_approval(run, approver="replacement-approver", priority=1)
    assert replay.to_dict() == before
    assert queue.lifecycle(run.run_id) == history


@pytest.mark.parametrize("state", ["paused", "blocked", "waiting_input", "waiting_auth"])
def test_nonapproval_wait_keeps_identity_and_never_expires_as_rejection(queue, state):
    run, claimed = _claimed(queue, "original task")
    waiting = _finish(queue, run, claimed, "worker", state)
    assert waiting is not None and waiting.state == state
    assert not waiting.finished_at
    assert queue.enqueue_waiting_approval(run, approver="replacement") == waiting
    assert queue.resolve_approval(run.run_id, "approve", "owner") is None
    future = (datetime.fromisoformat(waiting.updated_at) + timedelta(days=2)).isoformat()
    assert queue.claim("another-worker", lease_seconds=30, now=future) is None
    assert queue.get(run.run_id).state == state
    assert not queue.lifecycle(run.run_id)["approval_requested_at"]


@pytest.mark.parametrize("run_state", ["failed", "blocked"])
def test_lost_completion_is_unknown_and_cannot_be_approved_or_requeued(queue, run_state):
    from app.application.agent_orchestrator.task_execution_models import dispatched_run_state

    run, claim = _claimed(queue, "write once")
    _mark_effect(queue, run, claim, "worker", "original-write")
    run.status = run_state
    state, code = dispatched_run_state(run)
    uncertain = _finish(queue, run, claim, "worker", state, error_code=code or "timeout")
    assert uncertain is not None and uncertain.state == "unknown"
    assert uncertain.last_error_code == "needs_verification"
    assert not uncertain.finished_at
    assert queue.lifecycle(run.run_id)["effects"] == ["original-write"]
    assert queue.enqueue(run).state == "unknown"
    assert queue.resolve_approval(run.run_id, "approve", "owner") is None
    assert queue.transition(run.run_id, "completed") is None
    assert queue.claim("another-worker", lease_seconds=30) is None


@pytest.mark.parametrize(
    "interrupted_state",
    ["timed_out", "cancelled", "paused", "waiting_input", "waiting_auth", "waiting_approval"],
)
def test_unconfirmed_effect_stays_unknown_on_interruption(queue, interrupted_state):
    run, claim = _claimed(queue, "external write with missing receipt", "original-worker")
    assert _mark_effect(queue, run, claim, "original-worker", "external-write")

    interrupted = _finish(
        queue, run, claim, "original-worker", interrupted_state, error_code="timeout"
    )
    assert interrupted is not None
    assert (interrupted.state, interrupted.last_error_code) == ("unknown", "needs_verification")
    assert not interrupted.lease_owner and not interrupted.finished_at
    assert queue.lifecycle(run.run_id)["effects"] == ["external-write"]
    assert queue.enqueue(run).state == "unknown"
    assert queue.claim("replacement-worker", lease_seconds=30) is None
    assert _finish(queue, run, claim, "original-worker", "completed") is None
    assert queue.transition(run.run_id, "completed") is None


def test_missing_receipt_survives_sql_restart_and_duplicate_submission(tmp_path):
    db_path = tmp_path / "unconfirmed-effect.db"
    engine = create_engine(f"sqlite:///{db_path}")
    original = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="external write", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    original.enqueue(run, idempotency_key="request-1", fingerprint="same-body")
    claim = original.claim("first-worker", lease_seconds=30)
    assert claim is not None
    assert _mark_effect(original, run, claim, "first-worker", "business-write")
    assert _finish(original, run, claim, "first-worker", "timed_out").state == "unknown"
    engine.dispose()

    recovered_engine = create_engine(f"sqlite:///{db_path}")
    recovered = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=recovered_engine)
    )
    duplicate = AgentRun(user_id="owner", message="external write", status="queued")
    duplicate.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    result = recovered.enqueue(duplicate, idempotency_key="request-1", fingerprint="same-body")
    assert (result.run_id, result.state) == (run.run_id, "unknown")
    assert recovered.lifecycle(run.run_id)["effects"] == ["business-write"]
    assert recovered.claim("second-worker", lease_seconds=30) is None
    assert _finish(recovered, run, claim, "first-worker", "completed") is None
    recovered_engine.dispose()


@pytest.fixture
def sqlite_sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue.db'}")
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.mark.parametrize("receipt_variant", ["pending", "legacy", "missing", "contradictory"])
def test_raw_success_without_independent_receipt_never_clears_open_effect(
    sqlite_sessions, receipt_variant
):
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sqlite_sessions)
    run = AgentRun(user_id="owner", message="write completed before verification")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    step = AgentStep(
        node_id="write",
        tool_id="sales",
        action="create",
        status="completed",
        output={"success": True},
    )
    run.steps.append(step)
    if receipt_variant != "missing":
        run.tool_calls.append(
            ToolCall(
                step_id=step.step_id,
                node_id=step.node_id,
                tool_id=step.tool_id,
                action=step.action,
                status="completed",
                output={"success": receipt_variant != "contradictory"},
                metadata={
                    "verification_contract": {"protocol": "xcagi.result-verification.v1"},
                    "verification": {"status": "pending", "accepted": False},
                }
                if receipt_variant in {"pending", "contradictory"}
                else {},
            )
        )
    queue.enqueue(run)
    with queue.transaction() as db:
        book = SessionBook(db)
        body = book.get("agent", "tenant-a", run.run_id)
        body["effects"] = [step.step_id]
        book.put("agent", "tenant-a", run.run_id, body)
    with queue.transaction() as db:
        assert unresolved_effects(db, run, clear_confirmed=True) == [step.step_id]
        assert SessionBook(db).get("agent", "tenant-a", run.run_id)["effects"] == [step.step_id]


def test_stale_worker_cannot_clear_effects_or_append_lifecycle_history(queue):
    run, claim = _claimed(queue, "late receipt", "current-worker")
    _mark_effect(queue, run, claim, "current-worker", "original-write")
    before = queue.lifecycle(run.run_id)
    assert _finish(queue, run, claim, "stale-worker", "completed") is None
    assert queue.lifecycle(run.run_id) == before
    assert queue.get(run.run_id).lease_owner == "current-worker"


def _assert_stale_effect(queue, run, owner, claim, effect):
    from app.application.agent_orchestrator import task_dispatcher
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    token = task_dispatcher._open_effect.set((queue, run.run_id, owner, claim.execution_count))
    try:
        with pytest.raises(WorkerLeaseLost):
            task_dispatcher.note_open_effect(run.run_id, effect)
    finally:
        task_dispatcher._open_effect.reset(token)


def test_stale_worker_cannot_open_effect_or_poison_current_claim(queue):
    run, claim = _claimed(queue, "late dispatch", "current-worker")
    before = queue.lifecycle(run.run_id)
    _assert_stale_effect(queue, run, "stale-worker", claim, "must-not-write")
    assert queue.lifecycle(run.run_id) == before
    assert _mark_effect(queue, run, claim, "current-worker", "owned-write") is True
    assert queue.lifecycle(run.run_id)["effects"] == ["owned-write"]


def test_reused_owner_cannot_publish_from_an_older_claim(queue, monkeypatch):
    run = AgentRun(user_id="owner", message="same worker name after restart")
    queued = queue.enqueue(run)
    first = queue.claim("same-owner", lease_seconds=5, now=queued.available_at)
    assert first is not None
    now = (datetime.fromisoformat(first.lease_expires_at) + timedelta(seconds=1)).isoformat()
    _freeze_lease_clock(monkeypatch, now)
    second = queue.claim("same-owner", lease_seconds=60)
    assert second is not None and second.execution_count == first.execution_count + 1
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    assert [event["code"] for event in history["history"]] == [
        "task_enqueued",
        "worker_claimed",
        "worker_reclaimed",
    ]
    assert [event["execution_count"] for event in history["history"][1:]] == [1, 2]

    assert not queue.heartbeat(
        run.run_id, first.lease_owner, execution_count=first.execution_count, lease_seconds=600
    )
    assert not _mark_effect(queue, run, first, first.lease_owner, "old-effect")
    assert _finish(queue, run, first, first.lease_owner, "succeeded") is None
    _assert_stale_effect(queue, run, first.lease_owner, first, "old-tool-dispatch")
    assert queue.get(run.run_id).to_dict() == before
    assert queue.lifecycle(run.run_id) == history
    assert queue.heartbeat(
        run.run_id, second.lease_owner, execution_count=second.execution_count, lease_seconds=600
    )
    assert _finish(queue, run, second, second.lease_owner, "succeeded").state == "succeeded"


@pytest.mark.parametrize("generation", [None, 0, -1, True, "1"])
def test_invalid_claim_generation_cannot_mutate_queue(queue, generation):
    run, claim = _claimed(queue, "authority is mandatory", lease_seconds=60)
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    assert not queue.heartbeat(run.run_id, "worker", execution_count=generation, lease_seconds=60)
    assert not queue.mark_open_effect(run.run_id, owner_id="worker", execution_count=generation)
    assert queue.finish(run.run_id, "worker", "succeeded", execution_count=generation) is None
    assert not queue.mark_open_effect(
        run.run_id, owner_id="", execution_count=claim.execution_count
    )
    with pytest.raises(TypeError):
        queue.mark_open_effect(run.run_id)
    with pytest.raises(TypeError):
        queue.heartbeat(run.run_id, "worker", lease_seconds=60)
    with pytest.raises(TypeError):
        queue.finish(run.run_id, "worker", "succeeded")
    assert queue.get(run.run_id).to_dict() == before
    assert queue.lifecycle(run.run_id) == history


def test_sql_queue_claim_is_atomic_renewable_and_recoverable(sqlite_sessions) -> None:
    first = SQLAlchemyTaskExecutionRepository(session_factory=sqlite_sessions)
    second = SQLAlchemyTaskExecutionRepository(session_factory=sqlite_sessions)
    run = AgentRun(user_id="owner", message="并发任务", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    run.metadata["task_context"] = {"task_id": "task-atomic"}

    queued = first.enqueue(run, requested_by="owner", priority=10)
    assert set(second.list_for_run_ids([run.run_id, "missing"])) == {run.run_id}
    claim_time = datetime.fromisoformat(queued.available_at.replace("Z", "+00:00"))
    claimed = first.claim("worker-1", lease_seconds=10, now=claim_time.isoformat())

    assert claimed is not None
    assert claimed.state == "running"
    assert claimed.lease_owner == "worker-1"
    assert claimed.execution_count == 1
    assert second.claim("worker-2", lease_seconds=10, now=claim_time.isoformat()) is None
    lease = {"lease_seconds": 10, "execution_count": claimed.execution_count}
    assert second.heartbeat(run.run_id, "wrong-worker", **lease) is False
    assert first.heartbeat(run.run_id, "worker-1", **lease) is True
    assert _finish(second, run, claimed, "wrong-worker", "completed") is None

    expiry = (claim_time + timedelta(seconds=30)).isoformat()
    recovered = second.claim("worker-2", lease_seconds=10, now=expiry)
    assert recovered is not None
    assert recovered.lease_owner == "worker-2"
    assert recovered.execution_count == 2
    assert recovered.recovery_count == 1

    completed = _finish(first, run, recovered, "worker-2", "completed")
    assert completed is not None
    assert completed.state == "succeeded"
    assert completed.tenant_id == "tenant-a"
    assert completed.task_id == "task-atomic"
    assert completed.finished_at


def _claim_in_process(url, owner, ready, start, results, busy):
    engine = create_engine(url)
    repository = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=engine), auto_create=False
    )
    try:
        ready.put(owner)
        if not start.wait(15):
            raise RuntimeError("claim barrier timed out")
        # A dispatcher polls again when SQLite declines the writer lock. Only
        # repeat that pre-write failure, never an ambiguous claim or commit.
        deadline = time.monotonic() + 10
        while True:
            try:
                claimed = repository.claim(owner, lease_seconds=60)
                break
            except OperationalError as exc:
                if (
                    exc.connection_invalidated
                    or exc.statement != "BEGIN IMMEDIATE"
                    or getattr(exc.orig, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                    or time.monotonic() >= deadline
                ):
                    raise
                if busy is not None:
                    busy.put(owner)
                    busy = None
                time.sleep(0.02)
        results.put((owner, claimed.lease_owner if claimed else None))
    finally:
        engine.dispose()


@contextmanager
def _race(processes, engine=None):
    try:
        for process in processes:
            process.start()
        yield
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        if engine is not None:
            engine.dispose()


def _joined(processes):
    for process in processes:
        process.join(timeout=15)
        assert process.exitcode == 0


@pytest.mark.parametrize("hold_writer", [False, True])
def test_independent_processes_cannot_claim_the_same_run(tmp_path, hold_writer):
    import multiprocessing

    url = f"sqlite:///{tmp_path / 'process-queue.db'}"
    engine = create_engine(url)
    repository = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="race", status="queued")
    repository.enqueue(run)
    ctx = multiprocessing.get_context("spawn")
    ready, results = ctx.Queue(), ctx.Queue()
    busy = ctx.Queue() if hold_writer else None
    start = ctx.Event()
    processes = [
        ctx.Process(target=_claim_in_process, args=(url, owner, ready, start, results, busy))
        for owner in ("one", "two")
    ]
    with _race(processes, engine):
        assert {ready.get(timeout=15), ready.get(timeout=15)} == {"one", "two"}
        if busy is None:
            start.set()
        else:
            before = repository.get(run.run_id)
            history = repository.lifecycle(run.run_id)
            with engine.connect() as writer:
                writer.exec_driver_sql("BEGIN IMMEDIATE")
                start.set()
                assert {busy.get(timeout=10), busy.get(timeout=10)} == {"one", "two"}
                assert repository.get(run.run_id) == before
                assert repository.lifecycle(run.run_id) == history
        claims = dict(results.get(timeout=15) for _ in processes)
        assert set(claims) == {"one", "two"}
        assert sum(claim is not None for claim in claims.values()) == 1
        _joined(processes)
        stored = repository.get(run.run_id)
        assert stored.execution_count == 1
        assert stored.lease_owner in claims
        assert claims[stored.lease_owner] == stored.lease_owner


def _enqueue_in_process(url, connect_args, run_id, fingerprint, barrier, results):
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError

    from app.domain.task_lifecycle.control import TaskLifecycleError

    engine = create_engine(url, connect_args=connect_args)
    repository = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=engine), auto_create=False
    )

    @event.listens_for(engine, "before_cursor_execute")
    def race_insert(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("INSERT INTO task_lifecycle_idempotency"):
            barrier.wait(timeout=15)

    run = AgentRun(run_id=run_id, user_id="owner", message="same task", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    try:
        stored = repository.enqueue(run, idempotency_key="request-1", fingerprint=fingerprint)
        results.put(("queued", stored.run_id))
    except (TaskLifecycleError, IntegrityError) as error:
        results.put((type(error).__name__, run_id))
    finally:
        engine.dispose()


@pytest.mark.parametrize("fingerprint", ["same-body", "changed-body"])
def test_processes_share_idempotent_admission_or_report_conflicting_body(
    admission_sessions, fingerprint
):
    import multiprocessing

    factory = admission_sessions
    with factory() as db:
        engine = db.get_bind()
        connect_args = (
            {
                "options": "-csearch_path="
                + db.connection().exec_driver_sql("SHOW search_path").scalar_one()
            }
            if engine.dialect.name == "postgresql"
            else {}
        )
    repository = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    assert repository.get("schema-setup") is None
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    processes = [
        ctx.Process(
            target=_enqueue_in_process,
            args=(engine.url, connect_args, run_id, body, barrier, results),
        )
        for run_id, body in (("first", "same-body"), ("second", fingerprint))
    ]
    with _race(processes):
        outcomes = [results.get(timeout=20), results.get(timeout=20)]
        _joined(processes)
        expected = (
            ["queued", "queued"] if fingerprint == "same-body" else ["TaskLifecycleError", "queued"]
        )
        assert sorted(status for status, _ in outcomes) == sorted(expected)
        queued = [run_id for status, run_id in outcomes if status == "queued"]
        assert len(set(queued)) == 1
        reopened = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
        assert list(reopened.list_for_run_ids(["first", "second"])) == [queued[0]]
        claim = reopened.claim("one-worker", lease_seconds=60)
        assert claim is not None and claim.run_id == queued[0]
        assert reopened.claim("duplicate-worker", lease_seconds=60) is None
        assert reopened.mark_open_effect(
            queued[0], "write", owner_id="one-worker", execution_count=claim.execution_count
        )
        assert reopened.finish(
            queued[0],
            "one-worker",
            "failed",
            error_code="timeout",
            execution_count=claim.execution_count,
        ).state == ("unknown")
        retry = AgentRun(user_id="owner", message="same task", status="queued")
        retry.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
        original_body = "same-body" if queued[0] == "first" else fingerprint
        retained = reopened.enqueue(retry, idempotency_key="request-1", fingerprint=original_body)
        assert (retained.run_id, retained.state) == (queued[0], "unknown")
        assert reopened.get(retry.run_id) is None
        assert reopened.claim("replay-worker", lease_seconds=60) is None


def test_failed_queue_insert_rolls_back_idempotency_claim(admission_sessions, monkeypatch):
    factory = admission_sessions
    repository = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run = AgentRun(user_id="owner", message="admit once", status="queued")

    def fail_after_claim(*_args, **_kwargs):
        raise RuntimeError("queue persistence interrupted")

    monkeypatch.setattr(repository, "enqueue_in_session", fail_after_claim)
    with pytest.raises(RuntimeError, match="queue persistence interrupted"):
        repository.enqueue(run, idempotency_key="request-1", fingerprint="body")
    reopened = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
    assert reopened.get(run.run_id) is None
    accepted = reopened.enqueue(run, idempotency_key="request-1", fingerprint="body")
    assert accepted.run_id == run.run_id and accepted.state == "queued"


@pytest.fixture
def revision_stores(admission_sessions):
    return (
        admission_sessions,
        SQLAlchemyAgentRunRepository(session_factory=admission_sessions),
        SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions),
    )


def test_plan_revision_cas_has_one_winner_on_admission_backend(revision_stores):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    factory, repository, queue = revision_stores
    original = _failed_run(repository, new_ids=("new_0", "new_1"))
    queue._ensure_schema()
    candidates = [
        prepare_plan_revision(original, _proposal(original, new_id=f"new_{index}"))
        for index in range(2)
    ]
    barrier = threading.Barrier(2)

    def publish(candidate):
        barrier.wait(timeout=15)
        return repository.commit_plan_revision(candidate, original)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(publish, candidates))
    assert sorted(outcomes) == [False, True]
    reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    current = reopened.get(original.run_id)
    assert current.metadata["plan_revision"]["version"] == 1
    assert len(current.metadata["plan_revision"]["history"]) == 1
    assert current.metadata["ai_cost_units_total"] == original.metadata["ai_cost_units_total"]
    assert queue.get(original.run_id).state == "queued"
    assert queue.claim("revision-worker", run_id=original.run_id, lease_seconds=60) is not None
    assert queue.claim("duplicate-worker", run_id=original.run_id, lease_seconds=60) is None


def test_plan_revision_commit_failure_restores_admission_backend(revision_stores, monkeypatch):
    factory, repository, queue = revision_stores
    original = _failed_run(repository)
    queue.enqueue(original)
    queue.transition(original.run_id, "failed", error_code="permanent_failure")
    before_queue = queue.get(original.run_id).to_dict()
    candidate = prepare_plan_revision(original, _proposal(original))

    def fail_after_flush(session):
        session.flush()
        raise RuntimeError("revision commit interrupted")

    with monkeypatch.context() as commit_patch:
        commit_patch.setattr(factory.class_, "commit", fail_after_flush)
        with pytest.raises(RuntimeError, match="revision commit interrupted"):
            repository.commit_plan_revision(candidate, original)
    reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    assert reopened.get(original.run_id).to_dict() == original.to_dict()
    assert queue.get(original.run_id).to_dict() == before_queue
    # Restart reconstructs from the committed snapshot, never a mutated in-flight object.
    recovered = reopened.get(original.run_id)
    retry = prepare_plan_revision(recovered, _proposal(recovered))
    assert reopened.commit_plan_revision(retry, recovered)
    assert queue.get(original.run_id).state == "queued"


@pytest.fixture
def expired_claim(sqlite_sessions, monkeypatch):
    from app.application.agent_orchestrator import task_execution_sql_repository as sql_repo

    repository = SQLAlchemyTaskExecutionRepository(session_factory=sqlite_sessions)

    def expire(message, *, persist=False):
        run = AgentRun(user_id="owner", message=message, status="queued")
        if persist:
            SQLAlchemyAgentRunRepository(session_factory=sqlite_sessions).save(run)
        queued = repository.enqueue(run)
        now = datetime.fromisoformat(queued.available_at.replace("Z", "+00:00"))
        claim = repository.claim("old", lease_seconds=10, now=now.isoformat())
        assert claim is not None
        expired = (now + timedelta(seconds=10)).isoformat()
        monkeypatch.setattr(sql_repo, "utc_now_iso", lambda: expired)
        return repository, run, claim, now

    return expire


def test_expired_owner_cannot_renew_or_finish_before_replacement(expired_claim):
    repository, run, claimed, _ = expired_claim("expired")
    assert not repository.heartbeat(
        run.run_id, "old", lease_seconds=60, execution_count=claimed.execution_count
    )
    assert _finish(repository, run, claimed, "old", "completed") is None
    assert repository.get(run.run_id).state == "running"
    replacement = repository.claim("new", lease_seconds=60)
    assert replacement and replacement.lease_owner == "new"
    assert _finish(repository, run, claimed, "old", "failed") is None
    assert repository.get(run.run_id).lease_owner == "new"
    assert _finish(repository, run, replacement, "new", "completed").state == "succeeded"


def test_rejected_worker_finish_preserves_recovery_evidence(expired_claim, monkeypatch):
    from app.application.agent_orchestrator import task_execution_sql_repository as sql_repo

    repository, run, claim, now = expired_claim("receipt fence", persist=True)

    # An expired callback must not publish a transition even before replacement.
    before = repository.lifecycle(run.run_id)
    assert _finish(repository, run, claim, "old", "completed") is None
    assert repository.lifecycle(run.run_id) == before

    replacement_claim = repository.claim("replacement", lease_seconds=60)
    assert replacement_claim is not None
    _mark_effect(repository, run, replacement_claim, "replacement", "unconfirmed-business-write")
    before = repository.lifecycle(run.run_id)
    assert _finish(repository, run, claim, "old", "completed") is None
    assert repository.lifecycle(run.run_id) == before
    assert repository.get(run.run_id).lease_owner == "replacement"
    # Losing the new worker must still require reconciliation, never a new call.
    monkeypatch.setattr(sql_repo, "utc_now_iso", lambda: (now + timedelta(seconds=70)).isoformat())
    assert repository.claim("third", lease_seconds=60) is None
    assert repository.get(run.run_id).last_error_code == "needs_verification"
    assert repository.lifecycle(run.run_id)["effects"] == ["unconfirmed-business-write"]


def _break_storage(monkeypatch, runs, queue, message):
    class BrokenStore:
        def __init__(self):
            raise OSError(message)

    monkeypatch.setattr(runs, "SQLAlchemyAgentRunRepository", BrokenStore)
    monkeypatch.setattr(queue, "SQLAlchemyTaskExecutionRepository", BrokenStore)


def test_repository_initialization_failure_never_silently_accepts_volatile_runs(monkeypatch):
    from app.application.agent_orchestrator import run_repository as runs
    from app.application.agent_orchestrator import task_execution_repository as queue

    monkeypatch.delenv("FHD_ENV", raising=False)
    monkeypatch.delenv("XCAGI_AGENT_RUN_REQUIRE_DURABLE", raising=False)
    monkeypatch.setattr(runs, "_agent_run_repository", None)
    monkeypatch.setattr(queue, "_task_execution_repository", None)

    _break_storage(monkeypatch, runs, queue, "database unavailable")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="durable AgentRun"):
            runs.get_agent_run_repository()
        with pytest.raises(RuntimeError, match="durable task execution"):
            queue.get_task_execution_repository()
    assert runs._agent_run_repository is None
    assert queue._task_execution_repository is None


def test_explicit_rebinding_retires_disposed_queue_retained_by_failed_test(monkeypatch):
    from sqlalchemy.pool import StaticPool

    from app.application.agent_orchestrator import task_execution_repository as queue

    monkeypatch.setattr(queue, "_task_execution_repository", None)
    engine = create_engine("sqlite://", poolclass=StaticPool)
    retired = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="retired database", status="queued")
    retired.enqueue(run)
    queue.set_task_execution_repository_for_tests(retired)
    assert queue.locate_task_execution(run.run_id)[0] is retired
    engine.dispose()

    # A failed test's traceback retains its repositories after fixture teardown.
    # Looking up a different task must not reconnect to that discarded in-memory DB.
    queue.set_task_execution_repository_for_tests(None)
    current = queue.InMemoryTaskExecutionRepository()
    queue.set_task_execution_repository_for_tests(current)
    assert queue.locate_task_execution("next-test-task") == (None, None)
    current.enqueue(run)
    assert queue.locate_task_execution(run.run_id)[0] is current


def test_memory_mode_is_explicit_development_only_and_shared_by_run_and_queue(monkeypatch):
    from app.application.agent_orchestrator import run_repository as runs
    from app.application.agent_orchestrator import task_execution_repository as queue

    monkeypatch.setenv("XCAGI_AGENT_RUN_REQUIRE_DURABLE", "false")

    _break_storage(monkeypatch, runs, queue, "offline development mode")
    for environment in ("", "production", "prod", "staging", "development", "dev", "test"):
        monkeypatch.setenv("FHD_ENV", environment)
        monkeypatch.setattr(runs, "_agent_run_repository", None)
        monkeypatch.setattr(queue, "_task_execution_repository", None)
        monkeypatch.setattr(runs, "_agent_run_repository_status", {})
        if environment not in {"development", "dev", "test"}:
            with pytest.raises(RuntimeError):
                runs.get_agent_run_repository()
            with pytest.raises(RuntimeError):
                queue.get_task_execution_repository()
            continue
        assert isinstance(runs.get_agent_run_repository(), runs.InMemoryAgentRunRepository)
        assert isinstance(
            queue.get_task_execution_repository(), queue.InMemoryTaskExecutionRepository
        )
        assert (
            runs.get_agent_run_repository_status()["degraded_reason"] == "explicit development mode"
        )


@pytest.mark.parametrize("requested_by,priority", [("replacement", 1), ("", 999)])
def test_duplicate_enqueue_preserves_live_claim(queue, requested_by, priority):
    run, claim = _claimed(
        queue, "original claimed work", lease_seconds=60, requested_by="original", priority=100
    )
    assert _mark_effect(queue, run, claim, "worker", "original-effect")
    before = queue.get(run.run_id).to_dict()
    history = queue.lifecycle(run.run_id)
    for submit in (queue.enqueue, queue.enqueue_waiting_approval):
        assert submit(run, requested_by=requested_by, priority=priority).to_dict() == before
    assert queue.lifecycle(run.run_id) == history


@pytest.mark.parametrize("state", ["cancelled", "rejected"])
def test_terminal_control_preserves_uncertainty_but_not_historical_wait(state):
    from app.application.agent_orchestrator.task_execution_models import (
        dispatched_run_state,
        xiaox_queue_outcome,
    )

    run = AgentRun(user_id="owner", message="controlled task", status=state)
    run.final_output = {"pending_approval": True}
    assert dispatched_run_state(run) == (state, "")
    run.final_output["execution"] = {"outcome": "unknown"}
    assert dispatched_run_state(run) == ("unknown", "needs_verification")
    assert xiaox_queue_outcome({"execution_state": state}) == (state, "")
    for receipt in (
        {"reconciliation_required": True},
        {"execution": {"outcome": "unknown"}},
    ):
        assert xiaox_queue_outcome({"execution_state": state, **receipt}) == (
            "unknown", "needs_verification"
        )

def test_stale_sql_enqueue_cannot_overwrite_a_concurrent_worker_claim(sqlite_sessions):
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import TaskLifecycleError

    queue = SQLAlchemyTaskExecutionRepository(session_factory=sqlite_sessions)
    run = AgentRun(user_id="owner", message="original admission", status="queued")
    queue.enqueue(run, requested_by="original", priority=100)
    with sqlite_sessions() as stale:
        observed = stale.get(AgentTaskExecutionRecord, run.run_id)
        assert observed.state == "queued"
        assert queue.claim("worker", lease_seconds=60) is not None
        before = queue.get(run.run_id).to_dict()
        with pytest.raises(TaskLifecycleError, match="执行队列已变化"):
            queue.enqueue_in_session(stale, run, requested_by="other", priority=1)
        stale.rollback()
        assert queue.get(run.run_id).to_dict() == before
