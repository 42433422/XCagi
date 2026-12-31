"""Public issue submission has durable receipts; GitHub completion is not acceptance."""

import uuid

import pytest
from fastapi import HTTPException

from modstore_server import customer_ticket_github as bridge
from modstore_server.api.deps import require_admin
from modstore_server.app import app
from modstore_server.eventing import db_outbox
from modstore_server.models import User, get_session_factory
from modstore_server.models_cs import (
    CustomerServiceAction,
    CustomerServiceSession,
    CustomerServiceTicket,
)


@pytest.fixture
def ticket(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_GITHUB_TOKEN", "test-only-never-published")
    monkeypatch.setenv("MODSTORE_GITHUB_REPOSITORY", "42433422/XCMAX")
    monkeypatch.setenv("MODSTORE_PARA_GITHUB_DEVICE_ID", "github-worker-test")
    monkeypatch.setenv("MODSTORE_PARA_GITHUB_API_BASE", "https://para.example.test")
    monkeypatch.setenv("MODSTORE_PARA_GITHUB_AUTH_TOKEN", "test-only-para")
    with get_session_factory()() as db:
        from modstore_server.db.mac_control import MacControlSyncLease

        db.query(MacControlSyncLease).filter_by(id="github-worker").delete()
        user = User(username=uuid.uuid4().hex, password_hash="x", is_admin=True)
        owner = User(username=uuid.uuid4().hex, password_hash="x", is_admin=False)
        db.add_all([user, owner])
        db.flush()
        session = CustomerServiceSession(user_id=owner.id, channel="customer_issue_intake")
        db.add(session)
        db.flush()
        row = CustomerServiceTicket(
            user_id=owner.id,
            session_id=session.id,
            ticket_no=uuid.uuid4().hex,
            intent="product_issue",
            status="open",
            title="PRIVATE CUSTOMER TITLE",
            summary="PRIVATE IDENTITY AND ATTACHMENT",
            evidence_json='{"private":"support-bundle"}',
        )
        db.add(row)
        db.commit()
        db.refresh(user)
        db.refresh(row)
        ident = row.id
        db.expunge(user)
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[require_admin] = lambda: user
    yield ident
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


def _pending_for_ticket(ticket_id):
    with get_session_factory()() as db:
        ticket_no = db.get(CustomerServiceTicket, ticket_id).ticket_no
    return db_outbox.fetch_pending(aggregate_prefix=f"{ticket_no}:")


@pytest.fixture
def isolated_publisher_stub(monkeypatch):
    """Exercise downstream contracts only; production intentionally has no publisher."""
    from modstore_server import para_github_runner

    monkeypatch.setattr(para_github_runner, "publisher_capability", lambda: {"available": True})


DRAFT = {
    "title": "员工图谱显示故障",
    "body": "复现步骤：打开员工图谱。预期：员工节点正常展示。实际：节点空白。验收：重新打开有节点。",
    "confirm_public": True,
}


def test_publish_idempotent_and_private_source_never_sent(client, ticket, monkeypatch):
    sent = []

    def github(method, path, body=None):
        sent.append((method, path, body))
        return {"number": 123}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    for _ in range(2):
        result = client.post(path, json=DRAFT)
        assert result.status_code == 200, result.text
        assert result.json()["number"] == 123
    assert len(sent) == 1
    assert "PRIVATE" not in str(sent) and "support-bundle" not in str(sent)
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        assert row.status == "open" and row.summary == "PRIVATE IDENTITY AND ATTACHMENT"
        assert db.query(CustomerServiceAction).filter_by(ticket_id=ticket).count() == 1


def test_unknown_create_is_never_replayed_and_can_reconcile(client, ticket, monkeypatch):
    bodies = []

    def timeout(method, path, body=None):
        bodies.append(body)
        raise HTTPException(502, "uncertain")

    monkeypatch.setattr(bridge, "github", timeout)
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 502
    assert client.post(path, json=DRAFT).json()["status"] == "unknown"
    assert len(bodies) == 1

    def readback(method, path, body=None):
        assert method == "GET"
        if "issues?" in path:
            return [{"number": 123, "body": bodies[0]["body"]}]
        if path.endswith("issues/123"):
            return {"number": 123, "state": "closed"}
        return []

    monkeypatch.setattr(bridge, "github", readback)
    result = client.post(path + "/reconcile", json={})
    assert result.status_code == 200, result.text
    assert result.json()["issue"]["number"] == 123
    with get_session_factory()() as db:
        assert db.get(CustomerServiceTicket, ticket).status == "open"


def test_publish_requires_admin_public_review_and_open_product_ticket(client, ticket, monkeypatch):
    monkeypatch.setattr(bridge, "github", lambda *args: pytest.fail("must not publish"))
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json={**DRAFT, "confirm_public": False}).status_code == 422
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.status = "resolved"
        db.commit()
    assert client.post(path, json=DRAFT).status_code == 409

    def denied():
        raise HTTPException(403, "admin required")

    app.dependency_overrides[require_admin] = denied
    assert client.get(path).status_code == 403
    assert client.get("/api/customer-service/github/workspace").status_code == 403


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_legacy_unknown_execution_blocks_cloud_start(client, ticket, monkeypatch):
    from modstore_server import customer_ticket_execution

    monkeypatch.setattr(
        customer_ticket_execution, "_current_claim", lambda *args: (1, {"ok": False})
    )
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123})
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    result = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert result.status_code == 409 and "原执行任务" in result.text


def test_issue_links_original_owner_work_order_without_changing_status(client, ticket, monkeypatch):
    from modstore_server.work_order_api import (
        CandidateBody,
        _create_candidate,
        _find_by_issue,
    )

    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        candidate = _create_candidate(
            db,
            CandidateBody(
                source="client_ai_product_issue",
                dedup_key=uuid.uuid4().hex,
                reason="product_defect",
                context={"customer_reported": True, "customer_user_id": row.user_id},
            ),
        )
        row.evidence_json = bridge.json_dumps({"work_order_id": candidate["wo_id"]})
        db.commit()
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 987})
    response = client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT)
    assert response.status_code == 200, response.text
    with get_session_factory()() as db:
        view = _find_by_issue(db, 987)
        assert view and view["wo_id"] == candidate["wo_id"]
        assert db.get(CustomerServiceTicket, ticket).status == "open"


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_start_uses_existing_employee_outbox_once_without_model_or_workflow_dispatch(
    client, ticket, monkeypatch
):
    calls = []

    def github(method, path, body=None):
        calls.append((method, path))
        assert "/actions/" not in path
        return {"number": 123} if method == "POST" else {"state": "open"}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    request = {"request_id": str(uuid.uuid4())}
    first = client.post(path + "/start", json=request)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "queued"
    assert (
        client.post(path + "/start", json={"request_id": str(uuid.uuid4())}).json() == first.json()
    )
    rows = _pending_for_ticket(ticket)
    assert len(rows) == 1
    assert rows[0].payload["ticket_id"] == ticket
    assert rows[0].payload["github_workspace"]["issue_number"] == 123
    with get_session_factory()() as db:
        action = (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .one()
        )
        assert rows[0].payload["github_workspace"]["action_id"] == action.id
    assert len([c for c in calls if c[0] == "POST"]) == 1


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_no_cloud_para_binding_means_no_dispatch(client, ticket, monkeypatch):
    monkeypatch.delenv("MODSTORE_PARA_GITHUB_DEVICE_ID")
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123})
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    response = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert response.status_code == 503 and "GitHub 临时" in response.text
    with get_session_factory()() as db:
        assert (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .count()
            == 0
        )


def test_private_mod_does_not_enter_public_shared_repair(client, ticket, monkeypatch):
    with get_session_factory()() as db:
        db.get(CustomerServiceTicket, ticket).evidence_json = '{"issue_domain":"custom"}'
        db.commit()
    monkeypatch.setattr(bridge, "github", lambda *args: pytest.fail("private Mod must not publish"))
    result = client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT)
    assert result.status_code == 409


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_github_runner_acknowledgement_then_original_outbox_incident(client, ticket, monkeypatch):
    from datetime import UTC, datetime

    import httpx

    from modstore_server import customer_issue_intake as intake
    from modstore_server import incident_bus
    from modstore_server import para_github_runner as runner
    from modstore_server.models import IncidentEvent

    request_id = str(uuid.uuid4())
    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
            return {} if path.endswith("dispatches") else {"number": 123}
        if path.endswith("issues/123"):
            return {"state": "open"}
        if "?event=" in path:
            return {
                "workflow_runs": [
                    {
                        "id": 456,
                        "head_branch": "main",
                        "display_title": f"para-workspace-{request_id}",
                    }
                ]
            }
        return {"status": "in_progress", "run_attempt": 1}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    client.post(path + "/start", json={"request_id": request_id})
    (record,) = _pending_for_ticket(ticket)
    real_client = httpx.Client
    device = {
        "id": "github-worker-test",
        "status": "online",
        "lastSeen": datetime.now(UTC).isoformat(),
        "tools": [{"toolName": "codex", "status": "idle"}],
        "capabilities": {
            "github_actions": True,
            "github_request_id": request_id,
            "github_run_id": "456",
            "github_run_attempt": "1",
        },
    }
    monkeypatch.setattr(
        runner.httpx,
        "Client",
        lambda **kw: real_client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"devices": [device]})
            )
        ),
    )
    observed = []

    def publish(kind, payload, *, source, fingerprint, dedupe_minutes, inbox_key):
        eid, _ = intake._persist_incident(
            kind, payload, source, fingerprint, dedupe_minutes, inbox_key
        )
        observed.append((eid, payload))
        return eid

    monkeypatch.setattr(incident_bus, "publish", publish)
    first = intake.dispatch_issue_event(record.to_envelope())
    assert first["skipped"] and not first["ok"] and not observed
    assert intake.dispatch_issue_event(record.to_envelope())["ok"]
    assert len([p for p in posts if p.endswith("dispatches")]) == 1
    eid, payload = observed[0]
    assert payload["github_workspace"]["public_summary"].startswith(DRAFT["body"])
    from modstore_server.incident_team_dispatch import member_runtime_input

    public_runtime = member_runtime_input(
        employee_id="original-code-employee",
        role="fix",
        event_id=eid,
        team_plan={},
        payload=payload,
        event_type="ops.intake.customer_ticket",
        source="customer_ticket",
        route={},
        attempt_id=uuid.uuid4().hex,
    )
    assert "PRIVATE" not in str(public_runtime)
    assert public_runtime["incident"]["summary"].startswith(DRAFT["body"])
    from modstore_server import para_delegate_handler

    request = para_delegate_handler._build_request(
        task=DRAFT["body"],
        input_data=public_runtime,
        employee_id="original-code-employee",
    )
    assert request["title"].startswith("[xcmax:") and request["max_attempts"] == 1
    assert "PRIVATE" not in para_delegate_handler._build_para_prompt(request)
    with get_session_factory()() as db:
        assert bridge.authorized_incident(db, payload, eid)
        assert not bridge.authorized_incident(db, payload, eid + 1)
        event = db.get(IncidentEvent, eid)
        attempt = uuid.uuid4().hex
        event.payload_json = bridge.json_dumps(
            {
                **payload,
                "_team_claim": {
                    "team": [
                        {
                            "role": "fix",
                            "employee_id": "original-code-employee",
                            "attempt_id": attempt,
                            "status": "dispatching",
                        }
                    ]
                },
            }
        )
        db.commit()
        runtime = {
            "_trusted_incident_team_execution": True,
            "event_id": eid,
            "role": "fix",
            "attempt_id": attempt,
            "github_workspace": payload["github_workspace"],
        }
        assert runner.authorized_dispatch(runtime, "original-code-employee")
        assert not runner.authorized_dispatch(runtime, "other-employee")
        assert not runner.authorized_dispatch(
            {**runtime, "attempt_id": uuid.uuid4().hex}, "original-code-employee"
        )
        event.payload_json = bridge.json_dumps(
            {
                **payload,
                "_team_claim": {
                    "ok": True,
                    "team": [
                        {
                            "role": "fix",
                            "employee_id": "original-code-employee",
                            "ok": True,
                            "status": "completed",
                        }
                    ],
                },
            }
        )
        db.commit()
        status = runner.run_status(db, request_id)
        assert status["finished"] and status["conclusion"] == "success"
        assert status["jobs"][0]["employee_id"] == "original-code-employee"
        assert "PRIVATE" not in str(status)


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_uncertain_workflow_dispatch_is_not_replayed(client, ticket, monkeypatch):
    from modstore_server import para_github_runner as runner

    path = f"/api/customer-service/tickets/{ticket}/github"
    monkeypatch.setattr(bridge, "github", lambda *a: {"number": 123, "state": "open"})
    client.post(path, json=DRAFT)
    client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    (record,) = _pending_for_ticket(ticket)
    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
            raise HTTPException(502, "unknown")
        return {"workflow_runs": []}

    monkeypatch.setattr(bridge, "github", github)
    with get_session_factory()() as db:
        for _ in range(3):
            assert not runner.ensure_runner(db, record.payload)
        assert len(posts) == 1
        assert (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .one()
            .status
            == "unknown"
        )


@pytest.mark.parametrize("before_slot_claim", [False, True])
def test_revocation_fences_github_runner_at_slot_claim(
    client, ticket, monkeypatch, isolated_publisher_stub, before_slot_claim
):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner
    from modstore_server.db.mac_control import MacControlSyncLease

    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
        return {"number": 123, "state": "open"}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}"
    admin = app.dependency_overrides[require_admin]()
    assert (
        client.post(
            f"{path}/assign", json={"assignee_id": admin.id, "reason": "接手原工单"}
        ).status_code
        == 200
    )
    assert client.post(f"{path}/github", json=DRAFT).status_code == 200
    assert (
        client.post(f"{path}/github/start", json={"request_id": str(uuid.uuid4())}).status_code
        == 200
    )
    (record,) = _pending_for_ticket(ticket)
    original_claim = runner._claim_worker_slot

    def claim_and_revoke(db, row):
        if not before_slot_claim:
            assert original_claim(db, row)
        result = client.post(
            f"{path}/dispatch-revoke",
            json={"request_id": str(uuid.uuid4()), "note": "原单保留，此次不再启动临时执行器。"},
        )
        assert result.status_code == 200, result.text
        assert result.json()["ticket"]["status"] == "open"
        assert (
            result.json()["ticket"]["dispatch_revocation"]["execution_stop"]["state"]
            == "dispatch_blocked"
        )
        return original_claim(db, row) if before_slot_claim else True

    monkeypatch.setattr(runner, "_claim_worker_slot", claim_and_revoke)
    result = intake.dispatch_issue_event(record.to_envelope())
    assert result["status"] == "blocked" and result["reason"] == "ticket_dispatch_revoked"
    assert not any(path.endswith("/dispatches") for path in posts)
    with get_session_factory()() as db:
        slot = db.get(MacControlSyncLease, "github-worker")
        assert not slot.owner


@pytest.mark.parametrize("already_acknowledged", [False, True])
def test_revoked_issued_runner_settles_without_another_github_post(
    client, ticket, monkeypatch, isolated_publisher_stub, already_acknowledged
):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner
    from modstore_server.db.mac_control import MacControlSyncLease
    from modstore_server.models import IncidentEvent, OutboxEvent

    request_id = str(uuid.uuid4())
    marker = f"para-workspace-{request_id}"
    workflow_runs = [
        {"id": 456, "head_branch": "main", "display_title": marker},
        {"id": 789, "head_branch": "main", "display_title": marker},
    ]
    run = {"id": 456, "run_attempt": 1, "status": "in_progress"}
    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
            return {"number": 123}
        if "/runs?" in path:
            return {"workflow_runs": workflow_runs}
        if path.endswith("/runs/456"):
            return run
        assert path.endswith("/issues/123")
        return {"state": "open"}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}"
    admin = app.dependency_overrides[require_admin]()
    assert (
        client.post(
            f"{path}/assign", json={"assignee_id": admin.id, "reason": "接手原工单"}
        ).status_code
        == 200
    )
    assert client.post(f"{path}/github", json=DRAFT).status_code == 200
    assert client.post(f"{path}/github/start", json={"request_id": request_id}).status_code == 200
    (record,) = _pending_for_ticket(ticket)
    envelope = record.to_envelope()
    assert intake.dispatch_issue_event(envelope)["ok"] is False
    revoked = client.post(
        f"{path}/dispatch-revoke",
        json={"request_id": str(uuid.uuid4()), "note": "保留原单并等待此前已派发执行器的回执。"},
    )
    assert revoked.status_code == 200
    assert (
        revoked.json()["ticket"]["dispatch_revocation"]["execution_stop"]["state"]
        == "stop_unconfirmed"
    )
    if already_acknowledged:
        assert db_outbox.mark_dispatched(record.id)

    with get_session_factory()() as db:
        previous = db.get(CustomerServiceAction, record.payload["github_workspace"]["action_id"])
        other_owner = User(username=uuid.uuid4().hex, password_hash="x")
        db.add(other_owner)
        db.flush()
        session = CustomerServiceSession(user_id=other_owner.id)
        db.add(session)
        db.flush()
        other_ticket = CustomerServiceTicket(
            user_id=other_owner.id,
            session_id=session.id,
            ticket_no=uuid.uuid4().hex,
            title="独立客户的下一张工单",
        )
        db.add(other_ticket)
        db.flush()
        next_action = bridge.build_action(
            db,
            ticket_id=other_ticket.id,
            user_id=other_owner.id,
            action_type=bridge.RUN_ACTION,
            target_type="github",
            target_id="next",
            request={"repository": "42433422/XCMAX"},
        )
        db.commit()

        def check_again():
            if already_acknowledged:
                return runner._claim_worker_slot(db, next_action)
            return intake.dispatch_issue_event(envelope)["ok"]

        assert not check_again()  # An ambiguous GitHub marker must not release the slot.
        db.refresh(previous)
        assert "run_id" not in bridge.json_loads(previous.result_json, {})
        workflow_runs.pop()
        assert not check_again()  # Unique identity, but still in progress.
        db.refresh(previous)
        assert bridge.json_loads(previous.result_json, {})["run_id"] == 456
        assert db.get(MacControlSyncLease, "github-worker").owner == str(previous.id)
        assert db.get(OutboxEvent, record.id).status == (
            "dispatched" if already_acknowledged else "pending"
        )

        row = {"role": "fix", "status": "dispatching", "attempt_id": "old-para-attempt"}
        payload = {**record.payload, "_team_claim": {"team": [row]}}
        event_id, _ = intake._persist_incident(
            intake.INTAKE_EVENT,
            payload,
            "customer-issue-intake",
            uuid.uuid4().hex,
            60,
            envelope["id"],
        )
        run.update(status="completed", conclusion="cancelled")
        assert not check_again()  # The VM ended; the prior durable attempt still lacks a receipt.
        row.update(status="cancelled")
        db.get(IncidentEvent, event_id).payload_json = bridge.json_dumps(payload)
        db.commit()
        assert check_again()
        if not already_acknowledged:
            assert db_outbox.mark_dispatched(record.id)
            assert runner._claim_worker_slot(db, next_action)
        runner._record_runner_submission(db, previous, "requested")
        assert not runner._save(db, previous, "running")
        db.refresh(previous)
        assert previous.status == "runner_stopped"
        assert bridge.json_loads(previous.result_json, {})["run_id"] == 456
        assert db.get(OutboxEvent, record.id).status == "dispatched"
        assert db.get(MacControlSyncLease, "github-worker").owner == str(next_action.id)
        assert db.get(CustomerServiceTicket, ticket).status == "open"
    assert posts == [
        "/repos/42433422/XCMAX/issues",
        f"/repos/42433422/XCMAX/actions/workflows/{runner.WORKFLOW}/dispatches",
    ]


def test_revocation_between_runner_ready_and_incident_publish(client, ticket, monkeypatch):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner

    admin = app.dependency_overrides[require_admin]()
    path = f"/api/customer-service/tickets/{ticket}"
    assert (
        client.post(
            f"{path}/assign", json={"assignee_id": admin.id, "reason": "接手原工单"}
        ).status_code
        == 200
    )
    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ticket)
        payload = {
            "ticket_id": ticket,
            "user_id": original.user_id,
            "github_workspace": {"action_id": 1},
        }

    def ready_during_revocation(_db, _payload):
        stopped = client.post(
            f"{path}/dispatch-revoke",
            json={"request_id": str(uuid.uuid4()), "note": "撤销后续新派发，保留原工单处理记录。"},
        )
        assert stopped.status_code == 200
        return True

    monkeypatch.setattr(runner, "ensure_runner", ready_during_revocation)
    monkeypatch.setattr(
        "modstore_server.incident_bus.publish",
        lambda *args, **kwargs: pytest.fail("Stale readiness must not publish another incident"),
    )
    result = intake.dispatch_issue_event({"id": "stale-ready-envelope", "data": payload})
    assert result["ok"] is False and result["skipped"] is True


def test_github_fix_receipt_is_bound_to_pushed_branch_and_commit(ticket, monkeypatch):
    from modstore_server.para_github_runner import verified_code_identity

    value = {
        "source": "executor_git_readback",
        "pushed": True,
        "branch": "devfleet/codex/test",
        "commit_sha": "a" * 40,
        "archive_sha256": "b" * 64,
    }
    snapshot = {
        "subtasks": [{"branch": value["branch"]}],
        "logs_tail": [{"content": bridge.json_dumps(value)}],
    }
    monkeypatch.setattr(bridge, "github", lambda *args: {"object": {"sha": "a" * 40}})
    assert verified_code_identity(snapshot)["commit_sha"] == "a" * 40
    monkeypatch.setattr(bridge, "github", lambda *args: {"object": {"sha": "c" * 40}})
    with pytest.raises(ValueError, match="不一致"):
        verified_code_identity(snapshot)
    snapshot["subtasks"] = [{"branch": "unrelated"}]
    with pytest.raises(ValueError, match="缺少"):
        verified_code_identity(snapshot)


def test_worker_slot_keeps_pending_jobs_in_management_until_prior_run_is_settled(
    ticket, monkeypatch
):
    from modstore_server import para_github_runner as runner

    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ticket)
        actions = [
            bridge.build_action(
                db,
                ticket_id=ticket,
                user_id=original.user_id,
                action_type=bridge.RUN_ACTION,
                target_type="github",
                target_id=str(i),
                request={"repository": "42433422/XCMAX"},
            )
            for i in range(2)
        ]
        db.commit()
        assert runner._claim_worker_slot(db, actions[0])
        assert runner._claim_worker_slot(db, actions[0])
        assert not runner._claim_worker_slot(db, actions[1])  # Unknown dispatch remains owned.
        receipt = {
            "run_id": 123,
            "receipts": [{"state": "running", "requires_reconciliation": True}],
        }
        monkeypatch.setattr(bridge, "_execution", lambda *args: (receipt, []))
        monkeypatch.setattr(bridge, "github", lambda *args: {"status": "completed"})
        assert not runner._claim_worker_slot(
            db, actions[1]
        )  # Ending the VM is not task settlement.
        receipt["receipts"] = [{"state": "completed", "completed": True}]
        monkeypatch.setattr(bridge, "github", lambda *args: {"status": "in_progress"})
        assert not runner._claim_worker_slot(db, actions[1])
        monkeypatch.setattr(bridge, "github", lambda *args: {"status": "completed"})
        assert runner._claim_worker_slot(db, actions[1])
        assert actions[0].status == "runner_stopped"


def test_worker_slot_waits_for_completed_original_pr_repair_run(ticket, monkeypatch):
    from modstore_server import para_github_runner as runner
    from modstore_server.db.mac_control import MacControlSyncLease, MacControlTask

    run = {"status": "in_progress"}
    calls = []

    def github(method, path):
        calls.append((method, path))
        return run

    monkeypatch.setattr(bridge, "github", github)
    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ticket)
        action = bridge.build_action(
            db,
            ticket_id=ticket,
            user_id=original.user_id,
            action_type=bridge.RUN_ACTION,
            target_type="github",
            target_id="after-repair",
            request={"repository": "42433422/XCMAX"},
        )
        task_id = uuid.uuid4().hex
        db.add(
            MacControlTask(
                id=task_id,
                actor="test-repair",
                request_key=task_id,
                request_digest="a" * 64,
                request_json=bridge.json_dumps({"repository": "42433422/XCMAX"}),
                state="execution_completed",
                snapshot_json=bridge.json_dumps({"runner_intent": True, "run_id": 123}),
                created_at=0,
                updated_at=0,
            )
        )
        slot = MacControlSyncLease(id="github-worker", owner=f"repair:{task_id}", until=0)
        db.add(slot)
        db.commit()
        assert not runner._claim_worker_slot(db, action)
        assert slot.owner == f"repair:{task_id}"
        run["status"] = "completed"
        assert runner._claim_worker_slot(db, action)
        db.refresh(slot)
        assert slot.owner == str(action.id)
        assert calls == [("GET", "/repos/42433422/XCMAX/actions/runs/123")] * 2


@pytest.mark.parametrize("intent", ["product_issue", "custom_delivery"])
def test_private_prerequisite_only_publishes_reviewed_summary(client, ticket, monkeypatch, intent):
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.intent = intent
        row.evidence_json = bridge.json_dumps(
            {
                "issue_domain": "custom",
                "shared_core_prerequisite": "PRIVATE prerequisite",
            }
        )
        db.commit()
    sent = []
    monkeypatch.setattr(
        bridge,
        "github",
        lambda method, path, body=None: sent.append(body) or {"number": 124},
    )
    response = client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT)
    assert response.status_code == 200, response.text
    assert len(sent) == 1 and "PRIVATE" not in str(sent)
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        assert row.intent == intent and "PRIVATE" in row.summary


@pytest.mark.parametrize(
    "evidence",
    [
        {"shared_core_prerequisite": ""},
        {"shared_core_prerequisite": {"unsafe": "not text"}},
        {
            "shared_core_prerequisite": "host fix",
            "shared_core_prerequisite_release": "released",
        },
    ],
)
def test_private_prerequisite_rejects_missing_or_released_scope(
    client, ticket, monkeypatch, evidence
):
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.evidence_json = bridge.json_dumps({"issue_domain": "custom", **evidence})
        db.commit()
    monkeypatch.setattr(bridge, "github", lambda *a: pytest.fail("no external operation"))
    assert (
        client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT).status_code == 409
    )


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_private_prerequisite_start_keeps_private_delivery_and_scopes_host(
    client, ticket, monkeypatch
):

    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.intent = "custom_delivery"
        row.evidence_json = bridge.json_dumps(
            {
                "issue_domain": "custom",
                "shared_core_prerequisite": "PRIVATE host requirement",
            }
        )
        db.commit()
    monkeypatch.setattr(
        bridge,
        "github",
        lambda method, path, body=None: {"number": 124, "state": "open"},
    )
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    captured = []
    monkeypatch.setattr(
        db_outbox,
        "enqueue",
        lambda db, kind, key, payload, **kw: captured.append(payload),
    )
    response = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert response.status_code == 200, response.text
    assert len(captured) == 1
    assert captured[0]["intake_source"] == "private_mod_prerequisite"
    assert captured[0]["resolution"]["route"] == "shared_core"
    assert captured[0]["delivery_managed_by"] == "custom_delivery"
    assert captured[0]["github_workspace"]["issue_number"] == 124
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        assert row.intent == "custom_delivery" and "PRIVATE" in row.summary


def test_unavailable_publisher_blocks_start_and_reports_capability(client, ticket, monkeypatch):
    from modstore_server import para_github_runner as runner

    monkeypatch.setenv("PARA_GITHUB_ISOLATED_PUBLISHER", "true")
    monkeypatch.setattr(
        runner,
        "publisher_capability",
        lambda: {
            "available": False,
            "status": "blocked",
            "reason": "blocked_isolated_publisher_required",
        },
    )
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123})
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    monkeypatch.setattr(bridge, "github", lambda *args: pytest.fail("No GitHub call after block"))
    response = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert response.status_code == 503
    capability = runner.publisher_capability()
    assert capability == response.json()["detail"]
    assert capability["available"] is False
    assert capability["reason"] == "blocked_isolated_publisher_required"
    assert (
        client.get("/api/customer-service/github/workspace").json()["publisher_capability"]
        == capability
    )
    assert not _pending_for_ticket(ticket)
    with get_session_factory()() as db:
        assert (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .count()
            == 0
        )


def test_existing_queued_dispatch_becomes_durable_block_without_external_calls(
    client, ticket, monkeypatch
):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner

    request_id = str(uuid.uuid4())
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123, "state": "open"})
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    with monkeypatch.context() as permitted:
        permitted.setattr(runner, "publisher_capability", lambda: {"available": True})
        assert client.post(path + "/start", json={"request_id": request_id}).status_code == 200
    (record,) = _pending_for_ticket(ticket)
    monkeypatch.setattr(
        runner,
        "publisher_capability",
        lambda: {
            "available": False,
            "status": "blocked",
            "reason": "blocked_isolated_publisher_required",
        },
    )
    monkeypatch.setattr(
        bridge,
        "github",
        lambda *args: pytest.fail("Blocked runner must not call GitHub"),
    )
    result = intake.dispatch_issue_event(record.to_envelope())
    assert result["status"] == "blocked"
    assert result["reason"] == "blocked_isolated_publisher_required"
    with get_session_factory()() as db:
        assert runner.ensure_runner(db, record.payload) is None
        status = runner.run_status(db, request_id)
        assert status["finished"] is True
        assert status["status"] == "blocked"
        assert status["reason"] == "blocked_isolated_publisher_required"


def test_disabling_platform_pool_clears_waiting_allocation_before_dispatch(
    client, ticket, monkeypatch
):
    from modstore_server import para_github_runner as runner
    from modstore_server import para_model_admission
    from modstore_server.customer_service_tools import json_dumps, json_loads

    request_id = str(uuid.uuid4())
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123, "state": "open"})
    monkeypatch.setattr(runner, "publisher_capability", lambda: {"available": True})
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    assert client.post(path + "/start", json={"request_id": request_id}).status_code == 200
    (record,) = _pending_for_ticket(ticket)
    payload = record.payload
    monkeypatch.setattr(runner, "_claim_worker_slot", lambda *args: True)
    monkeypatch.setattr(
        para_model_admission, "platform_model_admission", lambda: {"status": "waiting"}
    )
    with get_session_factory()() as db:
        row = db.get(CustomerServiceAction, payload["github_workspace"]["action_id"])
        row.result_json = json_dumps({"existing": "preserved"})
        db.commit()
        assert runner.ensure_runner(db, payload) is False
        db.refresh(row)
        assert json_loads(row.result_json, {})["model_allocation"]["status"] == "waiting"
        monkeypatch.setattr(para_model_admission, "platform_model_admission", lambda: None)
        assert runner.ensure_runner(db, payload) is False
        db.refresh(row)
        assert row.status == "requested"
        assert json_loads(row.result_json, {}) == {"existing": "preserved"}


@pytest.fixture
def xiaox_turn(ticket, monkeypatch):
    import json

    from modstore_server import customer_ticket_xiaox as x
    from modstore_server.customer_issue_intake import enqueue_issue
    from modstore_server.services import llm

    monkeypatch.setenv("MODSTORE_XIAOX_AUTO_ISSUE", "1")
    monkeypatch.setattr(llm, "resolve_platform_bench_llm", lambda: ("platform", "test"))
    reviews = []
    requests = []

    async def review(provider, model, messages, **kwargs):
        reviews.append(messages)
        digest = json.loads(messages[-1]["content"])["digest"]
        return {"ok": True, "content": json.dumps({"approve": True, "digest": digest})}

    def github(method, path, body=None):
        requests.append((method, path, body))
        return {"number": 876, "state": "closed"}

    monkeypatch.setattr(llm, "chat_dispatch_via_platform_only", review)
    monkeypatch.setattr(bridge, "github", github)
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.summary = "员工市场无法卸载，13800000000 demo@example.invalid，甲乙公司内部资料"
        row.evidence_json = json.dumps(
            {
                "issue_domain": "platform",
                "intake_review": {
                    "disposition": "actionable",
                    "intent": "product_issue",
                },
                "support_bundle_base64": "PRIVATE LOGS",
                "git_sha": uuid.uuid4().hex + "a" * 8,
                "product_version": "1.2.3",
            }
        )
        enqueue_issue(db, row)
        digest = x._snapshot(row)
        db.commit()
    (record,) = db_outbox.fetch_pending(aggregate_prefix=digest)
    return x, record, reviews, requests


def test_xiaox_outbox_review_publish_and_follow_up(ticket, xiaox_turn, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from modstore_server.models_cs import (
        CustomerServiceAuditLog,
        CustomerServiceMessage,
    )

    x, record, reviews, requests = xiaox_turn
    monkeypatch.setattr(db_outbox, "fetch_pending", lambda **kw: [record])
    stats = db_outbox.drain(dispatcher=lambda *_: pytest.fail("external webhook"))
    assert stats["sent"] == 1
    assert x.dispatch(record)["ok"]
    assert len(reviews) == len(requests) == 1
    assert requests[0][0] == "POST" and "员工市场" in requests[0][2]["title"]
    for private in ("PRIVATE", "13800000000", "example.invalid", "甲乙公司"):
        assert private not in str(reviews) + str(requests) + str(record.payload)
    with get_session_factory()() as db:
        row = bridge._actions(db, ticket).one()
        assert bridge._receipt(row)["number"] == 876
        assert (
            db.query(CustomerServiceAuditLog)
            .filter_by(ticket_id=ticket, actor_type="xiaox")
            .count()
            >= 2
        )
        row.updated_at = datetime.now(UTC) - timedelta(hours=1)
        db.commit()
    x.sync_progress()
    x.sync_progress()
    with get_session_factory()() as db:
        messages = (
            db.query(CustomerServiceMessage)
            .filter_by(ticket_id=ticket)
            .order_by(CustomerServiceMessage.id)
            .all()
        )
        assert len(messages) == 2 and "仍需核对" in messages[-1].content
        assert db.get(CustomerServiceTicket, ticket).status == "open"
    assert [r[0] for r in requests] == ["POST", "GET"]


@pytest.mark.parametrize(
    "change", ["custom", "revoked", "unreviewed", "no_scope", "private", "closed"]
)
def test_xiaox_holds_unsafe_tickets(ticket, xiaox_turn, change):
    import json

    x, record, reviews, requests = xiaox_turn
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        data = json.loads(row.evidence_json)
        if change == "custom":
            data["issue_domain"] = "custom"
        if change == "revoked":
            data["dispatch_revocation"] = True
        if change == "unreviewed":
            data.pop("intake_review")
        if change == "no_scope":
            data.pop("issue_domain")
        if change == "private":
            row.summary += "私有定制"
        if change == "closed":
            row.status = "closed"
        row.evidence_json = json.dumps(data)
        assert x.public_draft(row) is None
        db.commit()
    assert x.dispatch(record)["skipped"]
    assert not requests and not reviews


@pytest.mark.parametrize("mode", ["deny", "tamper", "changed"])
def test_xiaox_does_not_publish_without_current_approval(ticket, xiaox_turn, monkeypatch, mode):
    import json

    from modstore_server.services import llm

    x, record, _, requests = xiaox_turn

    async def review(provider, model, messages, **kwargs):
        digest = json.loads(messages[-1]["content"])["digest"]
        if mode == "changed":
            with get_session_factory()() as db:
                db.get(CustomerServiceTicket, ticket).summary = "其他信息"
                db.commit()
        return {
            "ok": True,
            "content": json.dumps(
                {
                    "digest": "bad" if mode == "tamper" else digest,
                    "approve": mode != "deny",
                }
            ),
        }

    monkeypatch.setattr(llm, "chat_dispatch_via_platform_only", review)
    x.dispatch(record)
    assert not requests


def test_xiaox_unknown_publish_only_recovers(ticket, xiaox_turn, monkeypatch):
    from datetime import UTC, datetime, timedelta

    x, record, _, requests = xiaox_turn

    def lost(method, path, body=None):
        requests.append(method)
        if method == "POST":
            raise HTTPException(502, "timeout")
        with get_session_factory()() as db:
            marker = bridge._marker(db.get(CustomerServiceTicket, ticket))
        return [{"number": 778, "body": marker}]

    monkeypatch.setattr(bridge, "github", lost)
    x.dispatch(record)
    x.dispatch(record)
    with get_session_factory()() as db:
        row = bridge._actions(db, ticket).one()
        assert row.status == "unknown"
        row.updated_at = datetime.now(UTC) - timedelta(hours=1)
        db.commit()
    x.sync_progress()
    assert requests == ["POST", "GET"]
    with get_session_factory()() as db:
        assert bridge._receipt(bridge._actions(db, ticket).one())["number"] == 778


def test_xiaox_reuses_identical_build_and_problem(ticket, xiaox_turn):
    x, record, reviews, requests = xiaox_turn
    assert x.dispatch(record)["ok"]
    with get_session_factory()() as db:
        first = db.get(CustomerServiceTicket, ticket)
        second = CustomerServiceTicket(
            ticket_no=uuid.uuid4().hex,
            session_id=first.session_id,
            user_id=first.user_id,
            intent=first.intent,
            title=first.title,
            summary=first.summary,
            evidence_json=first.evidence_json,
        )
        db.add(second)
        db.flush()
        second_id = second.id
        x.enqueue(db, second)
        digest = x._snapshot(second)
        db.commit()
    (other,) = db_outbox.fetch_pending(aggregate_prefix=digest)
    assert x.dispatch(other)["ok"]
    assert len(requests) == 1
    with get_session_factory()() as db:
        assert bridge._receipt(bridge._actions(db, second_id).one())["number"] == 876


def test_public_draft_rejects_contact_details(client, ticket, monkeypatch):
    monkeypatch.setattr(bridge, "github", lambda *_: pytest.fail("must not publish"))
    for extra in (" 13800000000", " demo@example.invalid", " /Users/example/private"):
        response = client.post(
            f"/api/customer-service/tickets/{ticket}/github",
            json={**DRAFT, "body": DRAFT["body"] + extra},
        )
        assert response.status_code == 422


@pytest.mark.parametrize("channel", ["website", "desktop"])
def test_customer_routes_queue_xiaox_after_ticket_commit(client, ticket, monkeypatch, channel):
    from unittest.mock import AsyncMock

    from modstore_server import (
        customer_issue_api,
        customer_service_api,
    )
    from modstore_server import customer_ticket_xiaox as x
    from modstore_server.customer_ticket_intake_review import IntakeReview
    from tests.test_customer_service_api import _as_user, _make_user

    monkeypatch.setenv("MODSTORE_XIAOX_AUTO_ISSUE", "1")
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    monkeypatch.setattr(customer_service_api, "_schedule_customer_ticket_incident", lambda *_: None)
    text = "浅色模式/自选模型文字看不见"
    review = IntakeReview(
        disposition="actionable",
        intent="product_issue",
        reason="界面问题",
        evidence_excerpt=text,
    )
    for api in (customer_issue_api, customer_service_api):
        monkeypatch.setattr(api, "review_report_async", AsyncMock(return_value=review))
    owner = _make_user("support_auto")
    with _as_user(owner):
        if channel == "website":
            url = "/api/customer-service/chat"
            first = client.post(url, json={"message": text}).json()
            result = client.post(
                url, json={"message": "提交工单", "session_id": first["session"]["id"]}
            ).json()
            ident = result["ticket"]["id"]
        else:
            app.dependency_overrides[customer_issue_api.get_current_user] = lambda: (owner)
            result = client.post(
                "/api/customer-service/issues/intake",
                json={
                    "source": "customer_feedback",
                    "source_ref": uuid.uuid4().hex,
                    "description": text,
                    "title": "平台功能问题",
                    "issue_domain": "platform",
                },
            )
            assert result.status_code == 200, result.text
            ident = result.json()["ticket_id"]
    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ident)
        assert x.public_draft(original) is not None, original.evidence_json
        digest = x._snapshot(original)
    (record,) = db_outbox.fetch_pending(aggregate_prefix=digest)
    monkeypatch.setattr(x, "_review", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 912})
    assert x.dispatch(record)["ok"]
    with get_session_factory()() as db:
        assert bridge._receipt(bridge._actions(db, ident).one())["number"] == 912
        number = db.get(CustomerServiceTicket, ident).ticket_no
    with _as_user(owner):
        result = client.get("/api/customer-service/tickets", params={"search": number}).json()
        assert result["items"][0]["technical_progress"] == "open"
        reply = client.post(
            "/api/customer-service/chat", json={"message": "查工单 " + number}
        ).json()
        assert "技术问题已登记" in reply["message"]["content"]


def test_xiaox_worker_drains_only_review_events(xiaox_turn, monkeypatch):
    from threading import Event

    x, record, reviews, requests = xiaox_turn
    fetch = db_outbox.fetch_pending
    assert not fetch(aggregate_prefix=record.aggregate_id, issue_reviews=False)
    assert fetch(aggregate_prefix=record.aggregate_id, issue_reviews=True) == [record]
    done = Event()

    def selected(**kwargs):
        if not kwargs.get("issue_reviews"):
            return []
        return fetch(aggregate_prefix=record.aggregate_id, **kwargs)

    monkeypatch.setattr(db_outbox, "fetch_pending", selected)
    monkeypatch.setattr(x, "sync_progress", lambda: done.set())
    monkeypatch.setattr(
        "modstore_server.customer_issue_intake.recover_pending_incidents",
        lambda **kw: None,
    )
    worker = db_outbox.OutboxDispatcherWorker(interval_seconds=5)
    try:
        worker.start()
        worker.start()
        assert done.wait(4)
    finally:
        worker.stop()
    assert len(reviews) == len(requests) == 1
    assert not fetch(aggregate_prefix=record.aggregate_id)


def test_xiaox_disabled_or_missing_repository_holds_publication(xiaox_turn, monkeypatch):
    x, record, reviews, requests = xiaox_turn
    monkeypatch.delenv("MODSTORE_GITHUB_REPOSITORY")
    assert not x.dispatch(record)["ok"]
    monkeypatch.delenv("MODSTORE_XIAOX_AUTO_ISSUE")
    assert not x.dispatch(record)["ok"]
    assert not reviews and not requests


def test_transferred_issue_repository_is_resolved_by_read_before_only_post(monkeypatch):
    import httpx

    monkeypatch.setenv("MODSTORE_GITHUB_TOKEN", "fixture")
    calls = []
    body = {"title": "test", "body": "public"}
    suffix = "/issues?state=all&page=2"

    def request(method, url, **kwargs):
        assert kwargs["follow_redirects"] is False
        path = url.removeprefix("https://api.github.com")
        calls.append((method, path))
        req = httpx.Request(method, url)
        if path == "/repos/old/project" or path == "/repos/old/project" + suffix:
            target = "/repositories/321" + (suffix if "?" in path else "")
            return httpx.Response(
                301,
                request=req,
                headers={"location": "https://api.github.com" + target},
            )
        if path == "/repositories/321":
            return httpx.Response(200, request=req, json={"id": 321, "full_name": "new/project"})
        assert path == "/repos/new/project" + (suffix if method == "GET" else "/issues")
        if method == "POST":
            assert kwargs["json"] == body
            return httpx.Response(201, request=req, json={"number": 81})
        return httpx.Response(200, request=req, json=[{"number": 81}])

    monkeypatch.setattr(bridge.httpx, "request", request)
    assert bridge.github("POST", "/repos/old/project/issues", body) == {"number": 81}
    assert bridge.github("GET", "/repos/old/project" + suffix) == [{"number": 81}]
    assert [path for method, path in calls if method == "POST"] == ["/repos/new/project/issues"]


@pytest.mark.parametrize(
    "target",
    [
        "https://example.invalid/repositories/321",
        "https://api.github.com/repositories/321",
    ],
)
def test_unverified_repository_transfer_stops_before_post(monkeypatch, target):
    import httpx

    monkeypatch.setenv("MODSTORE_GITHUB_TOKEN", "fixture")

    def request(method, url, **kwargs):
        assert method == "GET" and url.startswith("https://api.github.com/")
        req = httpx.Request(method, url)
        if url.endswith("/321"):
            return httpx.Response(200, request=req, json={"id": 322, "full_name": "other/project"})
        return httpx.Response(301, request=req, headers={"location": target})

    monkeypatch.setattr(bridge.httpx, "request", request)
    with pytest.raises(HTTPException) as exc:
        bridge.github("POST", "/repos/old/project/issues", {"title": "example"})
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_xiaox_asks_for_structured_approval_without_reasoning_fallback(monkeypatch):
    from modstore_server import customer_ticket_xiaox, llm_chat_proxy, llm_key_resolver
    from modstore_server.services import llm

    monkeypatch.setattr(llm, "resolve_platform_bench_llm", lambda: ("litellm", "test"))
    monkeypatch.setattr(llm_key_resolver, "platform_api_key", lambda *_: "fixture")
    monkeypatch.setattr(llm_key_resolver, "platform_base_url", lambda *_: "https://example.invalid")

    async def dispatch(provider, **kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        assert kwargs["forbid_reasoning_fallback"] is True
        assert not kwargs.get("fallback_provider")
        return {"ok": True, "content": '{"approve": true, "digest": "test"}'}

    monkeypatch.setattr(llm_chat_proxy, "chat_dispatch", dispatch)
    assert await customer_ticket_xiaox._review({"title": "公开摘要"}, "test") is True


def _accepted_repair(ticket):
    """Fixture for a server-recorded release + original customer decision.
    Does not sign or generate real release metadata; only gates the close endpoint.
    """
    from datetime import UTC, datetime

    from modstore_server.customer_service_tools import (
        build_action,
        json_dumps,
        json_loads,
    )

    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        action = build_action(
            db,
            ticket_id=row.id,
            user_id=row.user_id,
            action_type="issue.repair.result",
            target_type="employee_change_request",
            target_id="4",
        )
        action.status = "completed"
        action.result_json = json_dumps({"team_verified": True, "change_request_id": 4})
        db.flush()
        now = datetime.now(UTC)
        row.status = "resolved"
        row.closed_at = now
        row.decision_status = "approved"
        evidence = json_loads(row.evidence_json, {})
        evidence["resolution"] = {
            "state": "resolved",
            "repair_verified": True,
            "repair_verified_by": "customer_decision",
            "closed_by_user_id": row.user_id,
            "release_target": {
                "ticket_id": row.id,
                "owner_user_id": row.user_id,
                "action_id": action.id,
                "change_request_id": 4,
                "fix_sha": "a" * 40,
                "head_sha": "b" * 40,
                "host_sha": "c" * 40,
                "signed_metadata_sha256": "d" * 64,
                "case_id": f"customer-confirmation:{row.id}:" + "a" * 40,
                "release_id": "synthetic-release",
                "bound_at": now.isoformat(),
                "pull_request": "https://github.com/42433422/XCMAX/pull/124",
                "required_checks": ["synthetic-check"],
            },
        }
        evidence["customer_decisions"] = [
            {"decision": "resolved", "user_id": row.user_id, "at": now.isoformat()}
        ]
        row.evidence_json = json_dumps(evidence)
        db.commit()


@pytest.fixture
def close_github(client, ticket, monkeypatch):
    """Simulated authorized GitHub transport; no network or real repository."""
    calls = []
    number = 100000 + ticket
    state = {
        "number": number,
        "original_number": number,
        "state": "open",
        "body": "",
        "lose_patch": False,
    }
    repo = "42433422/XCMAX"

    def issue():
        return {
            "number": state["number"],
            "state": state["state"],
            "body": state["body"],
            "html_url": f"https://github.com/{repo}/issues/{number}",
        }

    def github(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST" and path == f"/repos/{repo}/issues":
            state["body"] = body["body"]
            return issue()
        if method == "GET" and path == f"/repos/{repo}/issues/{number}/timeline?per_page=100":
            return []
        if method == "GET" and path == f"/repos/{repo}/pulls/124":
            return {
                "number": 124,
                "merged": True,
                "html_url": f"https://github.com/{repo}/pull/124",
                "base": {"ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": "b" * 40},
                "merge_commit_sha": "a" * 40,
            }
        if path == f"/repos/{repo}/issues/{number}" and method == "GET":
            return issue()
        if path == f"/repos/{repo}/issues/{number}" and method == "PATCH":
            assert body == {"state": "closed", "state_reason": "completed"}
            state["state"] = "closed"
            if state["lose_patch"]:
                raise HTTPException(502, "simulated lost response")
            return issue()
        pytest.fail(f"unexpected synthetic GitHub call {method} {path}")

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    return path + "/close", calls, state


def test_close_linked_issue_requires_formal_release_and_customer_acceptance(
    client, ticket, close_github
):
    path, calls, state = close_github
    close = {"expected_issue_number": state["original_number"], "confirm_close": True}
    assert client.post(path, json=close).status_code == 409
    assert not any(method == "PATCH" for method, *_ in calls)
    _accepted_repair(ticket)
    assert client.post(path, json={**close, "confirm_close": False}).status_code == 422
    assert (
        client.post(
            path, json={**close, "expected_issue_number": state["original_number"] + 1}
        ).status_code
        == 409
    )
    assert client.post(path, json={**close, "repository": "foreign/repo"}).status_code == 422
    for _ in range(2):
        result = client.post(path, json=close)
        assert result.status_code == 200, result.text
        assert result.json()["observed_closed"] is True
    assert state["state"] == "closed"
    detail = client.get(path.removesuffix("/close"))
    assert detail.status_code == 200, detail.text
    assert detail.json()["technical_close"]["state"] == "closed"
    assert sum(method == "PATCH" for method, *_ in calls) == 1


def test_close_lost_response_preserves_single_write_and_readback(client, ticket, close_github):
    path, calls, state = close_github
    _accepted_repair(ticket)
    state["lose_patch"] = True
    close = {"expected_issue_number": state["original_number"], "confirm_close": True}
    assert client.post(path, json=close).status_code == 502
    result = client.post(path, json=close)
    assert result.status_code == 200, result.text
    assert result.json()["state"] == "closed"
    assert sum(method == "PATCH" for method, *_ in calls) == 1
    # An externally reopened issue is not silently closed again.
    state["state"] = "open"
    assert client.post(path, json=close).status_code == 409
    assert sum(method == "PATCH" for method, *_ in calls) == 1


@pytest.mark.parametrize(
    "bad",
    [
        "unverified",
        "foreign_pr",
        "wrong_owner",
        "wrong_marker",
        "other_issue",
        "revoked",
        "stale_acceptance",
    ],
)
def test_close_denies_mismatched_or_unverified_repair(client, ticket, close_github, bad):
    from modstore_server.customer_service_tools import json_dumps, json_loads

    path, calls, state = close_github
    _accepted_repair(ticket)
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        evidence = json_loads(row.evidence_json, {})
        resolution = evidence["resolution"]
        if bad == "unverified":
            resolution["repair_verified_by"] = "incident_team"
        elif bad == "foreign_pr":
            resolution["release_target"][
                "pull_request"
            ] = "https://github.com/foreign/repo/pull/124"
        elif bad == "wrong_owner":
            evidence["customer_decisions"][-1]["user_id"] = 0
        elif bad == "revoked":
            evidence["dispatch_revocation"] = {"revoked": True}
        elif bad == "stale_acceptance":
            evidence["customer_decisions"][-1]["at"] = "2000-01-01T00:00:00+00:00"
        row.evidence_json = json_dumps(evidence)
        db.commit()
    if bad == "wrong_marker":
        state["body"] = "not the original issue"
    elif bad == "other_issue":
        state["number"] = 999
    assert (
        client.post(
            path,
            json={
                "expected_issue_number": state["original_number"],
                "confirm_close": True,
            },
        ).status_code
        == 409
    )
    assert not any(method == "PATCH" for method, *_ in calls)


def test_close_requires_current_admin(client, ticket, close_github):
    path, calls, state = close_github
    _accepted_repair(ticket)

    def denied():
        raise HTTPException(403, "admin required")

    app.dependency_overrides[require_admin] = denied
    assert (
        client.post(
            path,
            json={
                "expected_issue_number": state["original_number"],
                "confirm_close": True,
            },
        ).status_code
        == 403
    )
    assert not any(method == "PATCH" for method, *_ in calls)


def test_close_shared_issue_requires_separate_customer_review(client, ticket, close_github):
    from modstore_server.customer_service_tools import build_action, json_dumps

    path, calls, state = close_github
    _accepted_repair(ticket)
    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ticket)
        other = CustomerServiceTicket(
            user_id=original.user_id,
            session_id=original.session_id,
            ticket_no=uuid.uuid4().hex,
            intent="product_issue",
            status="processing",
            title="Synthetic secondary customer report",
        )
        db.add(other)
        db.flush()
        action = build_action(
            db,
            ticket_id=other.id,
            user_id=other.user_id,
            action_type=bridge.ISSUE_ACTION,
            target_type="github",
            target_id="issue",
            request={
                "repository": "42433422/XCMAX",
                "reuse_number": state["original_number"],
            },
        )
        action.status = "completed"
        action.result_json = json_dumps({"number": state["original_number"]})
        db.commit()
    result = client.post(
        path,
        json={"expected_issue_number": state["original_number"], "confirm_close": True},
    )
    assert result.status_code == 409
    assert not any(method == "PATCH" for method, *_ in calls)


def test_close_accepts_exact_owner_runtime_receipt(client, ticket, close_github):
    from modstore_server.customer_service_tools import json_dumps, json_loads

    path, calls, state = close_github
    _accepted_repair(ticket)
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        evidence = json_loads(row.evidence_json, {})
        resolution = evidence["resolution"]
        resolution["repair_verified_by"] = "customer_runtime_receipt"
        target = resolution["release_target"]
        evidence.pop("customer_decisions")
        evidence["host_receipts"] = [
            {
                "owner_user_id": row.user_id,
                "ticket_id": row.id,
                "verified": True,
                "customer_confirmed": True,
                "received_at": target["bound_at"],
                **{
                    key: target[key]
                    for key in (
                        "case_id",
                        "host_sha",
                        "release_id",
                        "signed_metadata_sha256",
                    )
                },
            }
        ]
        row.evidence_json = json_dumps(evidence)
        db.commit()
    response = client.post(
        path,
        json={"expected_issue_number": state["original_number"], "confirm_close": True},
    )
    assert response.status_code == 200, response.text
    assert sum(method == "PATCH" for method, *_ in calls) == 1


def test_public_issue_readback_digest_requires_exact_remote_safe_content(
    client, ticket, monkeypatch
):
    import hashlib
    import json

    posts = []
    remote = {}
    repo = "42433422/XCMAX"

    def github(method, path, body=None):
        if method == "POST":
            posts.append(body)
            remote.update(
                {
                    **body,
                    "number": 887,
                    "state": "open",
                    "html_url": f"https://github.com/{repo}/issues/887",
                }
            )
            return remote
        if path == f"/repos/{repo}/issues/887":
            return remote
        return []

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    read = client.get(path).json()
    digest = hashlib.sha256(
        json.dumps(
            [DRAFT["title"], DRAFT["body"]], ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()
    assert read["issue"]["public_content_sha256"] == digest
    assert DRAFT["body"] not in str(read)
    assert len(posts) == 1
    remote["body"] = "unexpected edit"
    assert "public_content_sha256" not in client.get(path).json()["issue"]
