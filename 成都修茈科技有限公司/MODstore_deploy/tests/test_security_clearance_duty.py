"""Synthetic verifier outcomes, real original SQLite todo storage and uniqueness."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from modstore_server import employee_autonomy_service, models, security_clearance_duty as duty
from modstore_server.self_maintenance_receipt_contract import DeploymentReceiptError


@pytest.fixture
def real_todos(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'guard.sqlite'}")
    models.PendingBriefTask.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(models, "get_session_factory", lambda: factory)
    monkeypatch.setattr(employee_autonomy_service, "get_session_factory", lambda: factory)
    # The original storage writes and unique key remain; no outbound events.
    monkeypatch.setattr(employee_autonomy_service, "_publish_event", lambda *a, **kw: None)
    yield factory
    engine.dispose()


def report(value, sha="a"*40):
    def verify(target):
        assert target == sha
        if not value.isdecimal():
            raise DeploymentReceiptError(value)
        return value
    gateway = SimpleNamespace(repository="42433422/XCagi", ref="main", verified_security_run=verify)
    return duty.inspect_clearance(sha, gateway=gateway)


@pytest.mark.parametrize("result, status", [
    ("42", "verified_security_report"),
    ("release_security_scan_unavailable", "signed_report_unavailable"),
    ("release_security_clearance_unverified", "verification_unavailable"),
])
def test_status_and_original_sql_queue(result, status, real_todos, monkeypatch):
    evidence = report(result)
    receipt = duty.record_clearance_followup("a"*40, inspect=lambda _: evidence)
    assert receipt["status"] == status and receipt["release_authorized"] is False
    assert receipt["todo_owner"] == ("deploy-release-officer" if result == "42" else "security-secrets-guard")
    assert duty.record_clearance_followup("a"*40, inspect=lambda _: evidence) == receipt
    monkeypatch.setattr(duty, "inspect_clearance", lambda _: evidence)
    assert duty.clearance_followup_readback("a"*40) == receipt
    with real_todos() as db:
        rows = db.query(models.PendingBriefTask).all()
        assert len(rows) == 1
        owner, ref, note, fp = duty._todo_identity(evidence)
        assert (rows[0].owner_employee_id, rows[0].source_ref, rows[0].task_brief, rows[0].fingerprint) == (owner, ref, note, fp)
        assert json.loads(rows[0].payload_json) == evidence


@pytest.mark.parametrize("change", [
    {"task_brief": "wrong old task"},
    {"fingerprint": "f"*64},
    {"owner_employee_id": "top-architect"},
    {"source_kind": "other"},
    {"status": "cancelled"},
    {"payload_json": "{}"},
    {"payload_json": "not-json"},
    {"payload_json": json.dumps({"release_authorized": True})},
])
def test_wrong_old_row_cannot_authorize_or_be_duplicated(real_todos, monkeypatch, change):
    evidence = report("release_security_scan_unavailable")
    duty.record_clearance_followup("a"*40, inspect=lambda _: evidence)
    with real_todos.begin() as db:
        row = db.query(models.PendingBriefTask).one()
        for key, value in change.items():
            setattr(row, key, value)
    monkeypatch.setattr(duty, "inspect_clearance", lambda _: evidence)
    with pytest.raises(ValueError):
        duty.clearance_followup_readback("a"*40)
    with pytest.raises(ValueError):
        duty.record_clearance_followup("a"*40, inspect=lambda _: evidence)
    with real_todos() as db:
        assert db.query(models.PendingBriefTask).count() == 1


def test_missing_status_drift_reuses_original_request(real_todos, monkeypatch):
    first = report("release_security_scan_unavailable")
    later = report("release_security_clearance_unverified")
    duty.record_clearance_followup("a"*40, inspect=lambda _: first)
    second = duty.record_clearance_followup("a"*40, inspect=lambda _: later)
    assert second["status"] == "verification_unavailable"
    monkeypatch.setattr(duty, "inspect_clearance", lambda _: later)
    assert duty.clearance_followup_readback("a"*40) == second
    with real_todos() as db:
        assert db.query(models.PendingBriefTask).count() == 1


def test_competing_original_unique_insert_reconciles_valid_winner(real_todos):
    evidence = report("42")
    # Deterministic interleaving: original enqueue wins, then losing write
    # experiences the real database uniqueness violation. No fake exception.
    def race(**kwargs):
        assert employee_autonomy_service.enqueue_daily_brief_todos(**kwargs)["created"] == 1
        owner, ref, note, fp = duty._todo_identity(evidence)
        with real_todos.begin() as db:
            db.add(models.PendingBriefTask(
                owner_employee_id=owner, source_ref=ref, task_brief=note,
                source_kind="daily_brief", fingerprint=fp, payload_json=json.dumps(evidence),
            ))
    receipt = duty.record_clearance_followup("a"*40, inspect=lambda _: evidence, enqueue=race)
    assert receipt["status"] == "verified_security_report"
    with real_todos() as db:
        assert db.query(models.PendingBriefTask).count() == 1


def test_wrong_repository_cannot_issue_approved_status():
    gateway = SimpleNamespace(repository="untrusted/repo", ref="main",
                              verified_security_run=lambda _: pytest.fail("untrusted verifier"))
    assert duty.inspect_clearance("a"*40, gateway=gateway)["status"] == "verification_unavailable"

@pytest.mark.parametrize("mutation", [
    {"source": "untrusted"}, {"release_sha": "b"*40},
    {"release_authorized": True}, {"security_run_id": "999"},
    {"status": "verified_security_report"},
])
def test_original_payload_shape_with_wrong_identity_rejected(real_todos, mutation):
    evidence = report("release_security_scan_unavailable")
    duty.record_clearance_followup("a"*40, inspect=lambda _: evidence)
    with real_todos.begin() as db:
        row = db.query(models.PendingBriefTask).one()
        row.payload_json = json.dumps({**evidence, **mutation})
    with pytest.raises(ValueError):
        duty.record_clearance_followup("a"*40, inspect=lambda _: evidence)


def test_verified_new_run_has_distinct_exact_identity(real_todos):
    first = report("42")
    second = report("43")
    old = duty.record_clearance_followup("a"*40, inspect=lambda _: first)
    new = duty.record_clearance_followup("a"*40, inspect=lambda _: second)
    assert old["todo_reference"] != new["todo_reference"]
    assert duty.record_clearance_followup("a"*40, inspect=lambda _: second) == new
    with real_todos() as db:
        assert db.query(models.PendingBriefTask).count() == 2


def test_collision_with_invalid_winner_does_not_certify(real_todos):
    evidence = report("42")
    def race(**kwargs):
        employee_autonomy_service.enqueue_daily_brief_todos(**kwargs)
        owner, ref, note, fp = duty._todo_identity(evidence)
        with real_todos.begin() as db:
            row = db.query(models.PendingBriefTask).one()
            row.payload_json = json.dumps({**evidence, "release_authorized": True})
        with real_todos.begin() as db:
            db.add(models.PendingBriefTask(owner_employee_id=owner, source_ref=ref,
                task_brief=note, source_kind="daily_brief", fingerprint=fp))
    with pytest.raises(ValueError):
        duty.record_clearance_followup("a"*40, inspect=lambda _: evidence, enqueue=race)
