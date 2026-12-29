"""A canonical, admitted and failed occurrence has at most one current-owner notice."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.employee_runtime import scheduler
from app.application.employee_runtime.scheduler_failure_notice import reconcile_cron_failure_notices
from app.db.models import NeuroEventLog
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.db.models.im import ImMessage
from app.db.models.mobile_notification import MobileNotificationOutbox
from app.db.models.user import Session as UserSession
from app.domain.task_lifecycle.control import SessionBook
from app.fastapi_routes.mobile_extensions.routes_devices import DeviceRoutes, DeviceRoutesPorts
from app.infrastructure.auth.dependencies import resolve_session_user
from app.utils.time import utc_now_naive
from tests.application.test_employee_cron_scoped_admission import enrolled
from tests.application.test_employee_runtime_scheduler import _reset_scheduler as _reset_scheduler
from tests.application.test_employee_runtime_scheduler import canonical_cron as canonical_cron
from tests.fixtures.backend_ci_isolation import trusted_actors_on_engine
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@pytest.fixture
def trusted_actor(monkeypatch, admission_sessions):
    with admission_sessions() as db:
        engine = db.get_bind()
    yield from trusted_actors_on_engine(engine, monkeypatch)


def check_busy_notice(case, job, run_id, scenario):
    """Hold each real fence until the observer has returned without a write."""
    from app.application.employee_runtime import scheduler_canonical as cron
    from app.db.models.user import User
    from app.domain.shared_services.user_preference_service import _lock_preference_write

    actor = case.actor

    def scan():
        # The dispatcher reuses its already initialized repository. A cold
        # repository would first take the independent schema bootstrap lock.
        return reconcile_cron_failure_notices(
            repository=case.repository, stopped=lambda: False, cursor={}
        )

    with ThreadPoolExecutor(max_workers=1) as worker:
        with actor.factory.begin() as locked:
            if scenario == "busy_enrollment":
                _lock_preference_write(
                    locked,
                    cron._REGISTRATION_PREFIX + cron.task_id(job, actor.context),
                    cron._REGISTRATION_KEY,
                )
            elif scenario == "busy_owner":
                locked.get(User, actor.user_id, with_for_update=True)
            elif scenario == "busy_session":
                locked.query(UserSession).filter_by(
                    session_id=actor.session_id
                ).with_for_update().one()
            elif scenario == "busy_history":
                from app.db.models.task_lifecycle import TaskLifecycleRecord

                key = ("agent", str(actor.tenant_id), run_id)
                assert locked.get(TaskLifecycleRecord, key, with_for_update=True)
            elif scenario == "busy_queue":
                locked.get(AgentTaskExecutionRecord, run_id, with_for_update=True)
            before = locked.query(MobileNotificationOutbox).count()
            assert worker.submit(scan).result(timeout=2) == 0
            assert locked.query(MobileNotificationOutbox).count() == before
            assert locked.get(AgentTaskExecutionRecord, run_id).execution_count == 1


def check_notice_history(case, run_id, scan, *, result_ready):
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    key = ("agent", str(case.actor.tenant_id), run_id)
    with case.actor.factory() as db:
        original = db.get(TaskLifecycleRecord, key).body_json
        before = set(db.query(MobileNotificationOutbox.id).all())
    for damage in (
        "{",
        "[]",
        '{"history":[],"effects":{}}',
        '{"history":[],"effects":["unsettled"],"effects":[]}',
        '{"history":[{"at":1e309}],"effects":[]}',
        '{"history":[{"to":"running"}],"effects":[]}',
        "{}",
        None,
    ):
        with case.actor.factory.begin() as db:
            row = db.get(TaskLifecycleRecord, key)
            if damage is None:
                db.delete(row)
            else:
                row.body_json = damage
        assert scan() == 0
        with case.actor.factory() as db:
            row = db.get(TaskLifecycleRecord, key)
            assert (row.body_json if row else None) == damage
            queue = db.get(AgentTaskExecutionRecord, run_id)
            assert queue.execution_count == 1
            if result_ready:
                assert queue.result_notice_pending
            assert set(db.query(MobileNotificationOutbox.id).all()) == before
    with case.actor.factory.begin() as db:
        db.add(
            TaskLifecycleRecord(
                module="agent", tenant_id=key[1], task_id=run_id, body_json=original
            )
        )


def check_rollback(actor, scan, kind):
    # A completed run can already own a separate task notification.
    with actor.factory() as db:
        before = set(db.query(MobileNotificationOutbox.id, MobileNotificationOutbox.title))
        assert not before if kind == "failure" else all(title != "定时任务结果已就绪" for _, title in before)

    def reject(mapper, connection, target):
        if target.event_type == f"cron.execution.{kind}_notice_queued":
            raise RuntimeError("notice transaction interrupted")

    event.listen(NeuroEventLog, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError, match="notice transaction interrupted"):
            scan()
    finally:
        event.remove(NeuroEventLog, "before_insert", reject)
    with actor.factory() as db:
        assert set(db.query(MobileNotificationOutbox.id, MobileNotificationOutbox.title)) == before
        assert db.query(ImMessage).count() == 0


def check_delivery(case, run_id, notice_id=None):
    actor = case.actor
    app = FastAPI()
    ports = DeviceRoutesPorts(
        database=actor.factory.begin, warning=lambda *_: None, ensure_outbox_table=lambda: None,
        ensure_mobile_device_table=lambda: None, now=utc_now_naive,
    )
    app.include_router(DeviceRoutes(ports, resolve_session_user).router)
    with TestClient(app) as client:
        def pending(user):
            response = client.get("/notifications/pending/ack-required", headers=user.headers)
            assert response.status_code == 200
            return response.json()["data"]["notifications"]

        rows = pending(actor)
        if notice_id is None:
            assert len(rows) == 1 and rows[0]["title"] == "定时任务执行失败"
            assert "temporary private task details" not in str(rows) and run_id in str(rows)
            notice_id = rows[0]["id"]
        assert notice_id in {row["id"] for row in rows}
        ack = f"/notifications/{notice_id}/delivered"
        for tenant in (99, actor.tenant_id):
            foreign = case.create_actor(tenant_id=tenant)
            assert pending(foreign) == []
            assert client.post(ack, headers=foreign.headers).status_code == 404
        for _ in range(2):
            response = client.post(ack, headers=actor.headers)
            assert response.status_code == 200 and response.json()["data"]["delivered"] is True
    with actor.factory() as db:
        saved = db.get(MobileNotificationOutbox, notice_id)
        assert saved.delivered and saved.read_at is None


ROW_LOCKS = ("busy_owner", "busy_session", "busy_queue", "busy_history")
RECOVERY = ("history_recovery", "busy_enrollment", *ROW_LOCKS, "rollback")


def notice_scenarios(scenarios):
    """Both databases cover enrollment contention. Only PostgreSQL has row locks."""
    return pytest.mark.parametrize(
        ("admission_sessions", "scenario"),
        [
            (backend, scenario)
            for backend in ("sqlite", "postgres")
            for scenario in scenarios
            if backend == "postgres" or scenario not in ROW_LOCKS
        ],
        indirect=["admission_sessions"],
    )


@notice_scenarios([
    "queued", *RECOVERY, "negative_execution_count", "late_opt_in", "renewed", "revoked",
    "unknown", "waiting", "success", "dependency", "cancelled", "disabled", "tenant_changed",
])
def test_original_failure_notice_requires_same_current_enrollment(
    canonical_cron, monkeypatch, scenario
):
    case = canonical_cron
    job, _ = enrolled(case, monkeypatch)
    actor = case.actor

    def opt(value):
        assert scheduler.set_employee_cron_registration(
            job.job_id,
            enabled=True,
            runtime_context=actor.context,
            notify_on_execution_failure=value,
        )["success"]

    if scenario != "late_opt_in":
        opt(True)
    tick = scheduler.run_employee_cron_job(job.job_id, source="cron")
    assert tick["admitted"] == 1, tick
    with actor.factory() as db:
        run_id = db.query(AgentRunRecord.run_id).one()[0]
    before = case.repository.get(run_id)
    if scenario == "late_opt_in":
        assert "cron_failure_notice_grant" not in before.metadata
        opt(True)
    else:
        assert before.metadata["cron_failure_notice_grant"]["grant"]
    if scenario == "renewed":
        opt(False)
        opt(True)

    if scenario != "waiting":
        # Original SQL scheduler admitted the occurrence. The test worker records
        # its known failure with the same original run and execution identity.
        case.queue.resolve_approval(run_id, "approve", str(actor.user_id))
        staged = AgentOrchestrator(repository=case.repository).stage_approved_run(
            run_id,
            approved_by=str(actor.user_id),
            approved_step_id=before.steps[0].step_id,
            runtime_context=actor.context,
        )
        assert staged is not None and staged.status == "queued"
        assert case.queue.claim("isolated-worker", lease_seconds=90, run_id=run_id)
        with case.repository.transaction() as db:
            original = case.repository._record_to_run(db.get(AgentRunRecord, run_id))
            original.status = "running"
            original.steps[0].status = "running"
            original.steps[0].output = {}
            original.final_output = {}
            case.repository.save_in_session(db, original)
        with case.repository.transaction() as db:
            terminal = {
                "cancelled": "cancelled",
                "success": "completed",
                "dependency": "blocked",
            }.get(scenario, "failed")
            queue_state = "succeeded" if terminal == "completed" else terminal
            original = case.repository._record_to_run(db.get(AgentRunRecord, run_id))
            original.status = terminal
            original.steps[0].status = "completed" if terminal == "completed" else terminal
            original.steps[0].output = {"execution_state": terminal, "ok": terminal == "completed"}
            original.final_output = dict(original.steps[0].output)
            original.error = "" if terminal == "completed" else "temporary private task details"
            original.add_event("run." + terminal, original.error)
            case.repository.save_in_session(db, original)
            assert (
                case.queue._transition(
                    run_id,
                    queue_state,
                    error_code="" if terminal == "completed" else "business_rule",
                    session=db,
                    expected_run=original,
                    owner_id="isolated-worker",
                    execution_count=1,
                    require_claim=True,
                ).state
                == queue_state
            )
            if scenario == "unknown":
                book = SessionBook(db)
                history = book.get("agent", str(actor.tenant_id), run_id)
                history["effects"] = ["original_unsettled_call"]
                book.put("agent", str(actor.tenant_id), run_id, history)

    if scenario == "revoked":
        with actor.factory.begin() as db:
            db.delete(db.query(UserSession).filter_by(session_id=actor.session_id).one())
    if scenario == "disabled":
        assert scheduler.set_employee_cron_registration(
            job.job_id, enabled=False, runtime_context=actor.context
        )["success"]
    if scenario == "tenant_changed":
        from app.db.models.user import User

        with actor.factory.begin() as db:
            db.get(User, actor.user_id).tenant_id = 99

    def scan():
        opened = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        return reconcile_cron_failure_notices(repository=opened, stopped=lambda: False, cursor={})

    if scenario == "negative_execution_count":
        with actor.factory.begin() as db:
            db.get(AgentTaskExecutionRecord, run_id).execution_count = -1
    if scenario == "history_recovery":
        check_notice_history(case, run_id, scan, result_ready=False)
    if scenario.startswith("busy_"):
        check_busy_notice(case, job, run_id, scenario)
    if scenario == "rollback":
        check_rollback(actor, scan, "failure")
    with ThreadPoolExecutor(max_workers=2) as workers:
        counts = list(workers.map(lambda _: scan(), range(2)))
    if scenario not in ("queued", *RECOVERY):
        assert sum(counts) == 0
        with actor.factory() as db:
            assert db.query(MobileNotificationOutbox).count() == db.query(ImMessage).count() == 0
        return
    assert sum(counts) == 1
    listed = next(
        item
        for item in scheduler.get_employee_cron_jobs(runtime_context=actor.context)
        if item["job_id"] == job.job_id
    )
    with actor.factory() as db:
        assert "定时任务执行失败" in db.query(ImMessage).one().body
    assert listed["last_status"] == "failed" and listed["result"]["run_id"] == run_id
    assert scan() == 0
    check_delivery(case, run_id)
    assert case.repository.get(run_id).status == "failed"
    assert case.queue.get(run_id).execution_count == 1


@pytest.mark.parametrize("budget", [7, 5000])
def test_notice_lock_budget_is_local_and_never_raises_shorter_limits(admission_sessions, budget):
    from app.application.employee_runtime.scheduler_failure_notice import _begin_notice_write

    engine = admission_sessions.kw["bind"]
    with engine.connect() as connection:
        sqlite = engine.dialect.name == "sqlite"
        query = (
            "PRAGMA busy_timeout"
            if sqlite
            else ("SELECT setting FROM pg_settings WHERE name = 'lock_timeout'")
        )
        initial = int(connection.exec_driver_sql(query).scalar_one())
        connection.commit()
        try:
            with admission_sessions(bind=connection) as db:
                if sqlite:
                    connection.exec_driver_sql(f"PRAGMA busy_timeout={budget}")
                else:
                    db.connection().exec_driver_sql(f"SET LOCAL lock_timeout = '{budget}ms'")
                _begin_notice_write(db, "test-registration")
                observed = int(connection.exec_driver_sql(query).scalar_one())
                assert observed == (budget if sqlite else min(budget, 50))
                db.rollback()
            assert int(connection.exec_driver_sql(query).scalar_one()) == (
                budget if sqlite else initial
            )
        finally:
            if sqlite:
                connection.exec_driver_sql(f"PRAGMA busy_timeout={initial}")
