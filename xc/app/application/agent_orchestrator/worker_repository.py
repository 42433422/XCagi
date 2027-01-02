"""Bind coherent state reads and worker writes to the same durable task storage."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from time import monotonic, sleep
from typing import TYPE_CHECKING

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import OperationalError
from xcagi_core import owns_lease

from app.application.agent_orchestrator.run_control import run_operation_lock
from app.utils.operational_errors import is_database_lock_error

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_repository import AgentRunRepository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_models import TaskExecutionRepository


class WorkerLeaseLost(RuntimeError):
    pass


class TaskStorageMismatch(ValueError):
    """Run facts and execution claims cannot be read from different stores."""


def assert_shared_task_storage(run_repository: object, execution_repository: object) -> object:
    """Check the current HOST bind; explicit memory adapters remain testable together."""
    from app.application.agent_orchestrator import task_execution_repository as queues
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    if isinstance(run_repository, ClaimedRunRepository):
        run_repository = run_repository._repository
    if isinstance(run_repository, InMemoryAgentRunRepository) and isinstance(
        execution_repository, queues.InMemoryTaskExecutionRepository
    ):
        return None
    if not isinstance(run_repository, SQLAlchemyAgentRunRepository) or not isinstance(
        execution_repository, queues.SQLAlchemyTaskExecutionRepository
    ):
        raise TaskStorageMismatch("task run and execution queue require matching SQL storage")
    with (
        run_repository.transaction(read_only=True) as runs,
        execution_repository.transaction(read_only=True) as executions,
    ):
        bind = runs.get_bind()
        if bind is not executions.get_bind():
            raise TaskStorageMismatch("task run and execution queue must share the HOST database")
        return bind


def execution_queue_for_runs(runs, *, execution_queue=None):
    """Use the original run database or its explicitly paired memory queue."""
    from app.application.agent_orchestrator import task_execution_repository as queues
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    if isinstance(runs, ClaimedRunRepository):
        runs = runs._repository
    if execution_queue is not None:
        assert_shared_task_storage(runs, execution_queue)
        if isinstance(execution_queue, queues.InMemoryTaskExecutionRepository) and (
            execution_queue._run_repository is not None
            and execution_queue._run_repository is not runs
        ):
            raise TaskStorageMismatch("execution queue belongs to another in-memory run store")
        return execution_queue
    if isinstance(runs, SQLAlchemyAgentRunRepository):
        return queues.SQLAlchemyTaskExecutionRepository(
            session_factory=runs._session_factory, auto_create=runs.allows_schema_setup
        )
    return queues.local_queue_for_runs(runs)


@contextmanager
def task_state_snapshot(
    runs: AgentRunRepository,
    queue: TaskExecutionRepository,
    *,
    expected_storage: object | None = None,
) -> Iterator[tuple[AgentRunRepository, TaskExecutionRepository]]:
    """Read all projections on one transaction. Finish reconciliation before opening it."""
    from sqlalchemy.orm import Session, sessionmaker

    from app.application.agent_orchestrator import task_execution_sql_repository as queues
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    bind = assert_shared_task_storage(runs, queue)
    if not isinstance(runs, SQLAlchemyAgentRunRepository):
        yield runs, queue
        return
    if not isinstance(queue, queues.SQLAlchemyTaskExecutionRepository):
        raise TaskStorageMismatch("任务和队列必须使用同一数据库")
    if not isinstance(bind, (Engine, Connection)):
        raise TaskStorageMismatch("任务状态需要 SQL 数据库绑定")
    if expected_storage is not None and bind is not expected_storage:
        raise TaskStorageMismatch("任务状态数据库已切换，不能复用旧缓存键")
    with bind.connect() if isinstance(bind, Engine) else nullcontext(bind) as connection:
        if connection.in_transaction():
            raise TaskStorageMismatch("任务状态快照必须拥有独立的只读事务")
        dialect, sql = connection.dialect.name, connection.exec_driver_sql
        restore_writes = False
        try:
            with connection.begin() as transaction:
                if dialect == "sqlite":
                    # Legacy sqlite3 does not start a physical transaction on SELECT.
                    driver = connection.connection.driver_connection
                    if driver is None:
                        raise TaskStorageMismatch("SQL 状态快照连接已关闭")
                    if not driver.in_transaction:
                        sql("BEGIN")
                    restore_writes = not sql("PRAGMA query_only").scalar_one()
                    sql("PRAGMA query_only = ON")
                elif dialect == "postgresql":
                    sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                else:
                    raise TaskStorageMismatch("任务状态快照需要 SQLite 或 PostgreSQL")
                factory = sessionmaker(bind=connection, join_transaction_mode="rollback_only")

                def reader_session() -> Session:
                    if not transaction.is_active:
                        raise TaskStorageMismatch("SQL 状态快照已失效")
                    return factory()

                yield (
                    SQLAlchemyAgentRunRepository(session_factory=reader_session, auto_create=False),
                    queues.SQLAlchemyTaskExecutionRepository(session_factory=reader_session, auto_create=False),
                )
                # An optional read may have caught an error that rolled the snapshot back.
                if not transaction.is_active:
                    raise TaskStorageMismatch("SQL 状态快照已失效")
        finally:
            if restore_writes and not connection.invalidated:
                sql("PRAGMA query_only = OFF")
                connection.rollback()


def lock_execution_claim(db, *, run_id, owner_id, execution_count, execution=None):
    """Lock the original queue generation and return its same-transaction recheck."""
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.task_execution_sql_repository import owned_claim
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    claim = owned_claim(db.query(Row).filter_by(run_id=run_id), owner_id, execution_count)
    claim = claim.filter(Row.lease_expires_at > utc_now_iso())
    if execution is not None:
        claim = claim.filter_by(
            task_id=execution.task_id, user_id=execution.user_id, tenant_id=execution.tenant_id
        )
    if claim.update({Row.lease_owner: owner_id}, synchronize_session=False) != 1:
        raise WorkerLeaseLost("worker lease expired or replaced before business write")

    def verify():
        # Sample time after the lock wait and the fresh SQL read, never the identity map.
        row = claim.with_entities(Row.state, Row.lease_owner, Row.execution_count, Row.lease_expires_at).one_or_none()
        if row is None or not owns_lease(row, owner_id, execution_count, utc_now_iso()):
            raise WorkerLeaseLost("worker lease expired or replaced before business write")

    verify()
    return verify


@contextmanager
def claimed_write(scope, execution, owner):
    """Retry only SQLite writer admission on a fresh repository session, never its body."""
    from app.application.agent_orchestrator import task_execution_sql_repository as sql

    count = execution.execution_count
    with ExitStack() as release, scope as db:
        bind = db.get_bind()
        fresh = isinstance(bind, Engine) and bind is db.bind and bind.dialect.name == "sqlite" and not db.in_transaction()
        if fresh:
            # Queue siblings before connection checkout, through commit or rollback.
            gate = run_operation_lock(f"sqlite.worker:{id(bind)}:{execution.run_id}:{count}")
            if not gate.acquire(timeout=1):
                raise TimeoutError("worker receipt writer is busy")
            release.callback(gate.release)
        deadline = monotonic() + sql._BUSY_SCAN_SECONDS if fresh else 0
        while True:
            try:
                with sql.poll_write_budget(db, sqlite_only=True) if fresh else nullcontext():
                    verify = lock_execution_claim(
                        db, run_id=execution.run_id, execution=execution, owner_id=owner, execution_count=count
                    )
                break
            except OperationalError as exc:
                if not fresh or exc.connection_invalidated or monotonic() >= deadline or not is_database_lock_error(exc):
                    raise
                db.rollback()
                sleep(0.005)
        yield db
        if fresh and db.in_transaction():  # An explicit CAS rollback has no pending publication.
            db.flush()
            verify()


def locked_queue_activities(db, queued, calls):
    """Lock all timed children by ID, then the queued run, on the claim transaction."""
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.db.models.agent import AgentRunRecord as Row
    from app.domain.task_lifecycle.queue_time_records import queue_activity

    query = db.query(Row)
    order = Row.run_id.collate("C") if db.get_bind().dialect.name == "postgresql" else Row.run_id
    children = sorted({c["child_run_id"] for c in calls if c.get("child_run_id")} - {queued.run_id})
    for offset in range(0, len(children), 200):
        previews = {}
        for row in query.filter(Row.run_id.in_(children[offset : offset + 200])).order_by(order):
            child = _record_to_run(row)
            if queue_activity(child):
                previews[row.run_id] = (row.payload_json, child)
        if not previews:
            continue
        locked = query.filter(Row.run_id.in_(previews)).order_by(order).with_for_update()
        for row in locked.populate_existing():
            payload, child = previews[row.run_id]
            if payload != row.payload_json:
                child = _record_to_run(row)
            if activity := queue_activity(child):
                yield child, activity
    if queue_activity(queued):
        row = query.filter_by(run_id=queued.run_id).with_for_update().populate_existing().one_or_none()
        current = _record_to_run(row) if row is not None else None
        if activity := queue_activity(current):
            yield current, activity


class ClaimedRunRepository:
    def __init__(self, repository: SQLAlchemyAgentRunRepository, execution, owner_id):
        self._repository = repository
        self._execution = copy.deepcopy(execution)
        self._owner_id = owner_id

    def _claim_transaction(self, run):
        from app.application.agent_orchestrator.task_execution_models import same_execution_run

        if run.run_id != self._execution.run_id:
            raise WorkerLeaseLost("worker attempted to save another run")
        if not same_execution_run(run, self._execution):
            raise WorkerLeaseLost("worker attempted to change the claimed task identity")
        return claimed_write(self._repository.transaction(), self._execution, self._owner_id)

    def save(self, run):
        with self._claim_transaction(run) as db:
            self._repository.save_in_session(db, run)
        return copy.deepcopy(run)

    def save_if_unchanged(self, run, previous, *, require_uncontrolled=False) -> bool:
        if previous.run_id != run.run_id:
            return False
        with self._claim_transaction(run) as db:
            return self._repository.save_if_unchanged_in_session(
                db, run, previous, require_uncontrolled=require_uncontrolled
            )

    def __getattr__(self, name):
        return getattr(self._repository, name)
