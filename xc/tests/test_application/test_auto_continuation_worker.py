"""A legacy grant cannot enqueue a waiting task or authorize a worker."""

import time

import pytest

from app.application.agent_orchestrator.approval_grant import ApprovalGrantError, ManualApprovalRequired, issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from app.db.models import Tenant
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.mark.parametrize("change", ["none", "expired", "parameters", "invalid", "owner_transferred"])
def test_worker_rechecks_automatic_waiting_step(change, trusted_actor, monkeypatch, tmp_path):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("SECRET_KEY", "worker-test-key-" * 4)
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    owner = trusted_actor(
        user_id=31, tenant_id=8, permissions=["customer.view", "business_db.read"]
    )
    successor = trusted_actor(user_id=32, tenant_id=8)
    with owner.factory.begin() as db:
        db.add(Tenant(id=8, code="dispatch-owner", owner_user_id=owner.user_id, is_active=True))
    monkeypatch.setattr("app.application.customer_app_service.get_customers_session", owner.factory)
    owner_id = str(owner.user_id)
    runs = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=owner.factory)
    params = {"entity": "customers"}
    node = WorkflowNode(
        node_id="read",
        tool_id="business_db",
        action="read",
        params=params,
        risk="low",
        idempotent=True,
    )
    step = AgentStep(
        node_id=node.node_id,
        tool_id=node.tool_id,
        action=node.action,
        params=dict(params),
        status="waiting_user",
        risk="low",
        idempotent=True,
    )
    run = AgentRun(
        user_id=owner_id,
        message="Read the customer directory",
        status="waiting_user",
        steps=[step],
        metadata={
            "runtime_context": {**owner.context, "chat_approval_mode": "full"},
            "plan": plan_to_dict(
                PlanGraph(plan_id="owner-read", intent="customers_query", nodes=[node])
            ),
        },
    )
    run.add_event(
        "step.waiting_user",
        "Read waiting for a decision",
        {
            "step_id": step.step_id,
            "tool_id": step.tool_id,
            "action": step.action,
            "risk": step.risk,
            "idempotent": step.idempotent,
        },
    )
    runs.save(run)
    queue.enqueue_waiting_approval(run, requested_by=owner_id, approver=owner_id)
    with monkeypatch.context() as clock:
        if change == "expired":
            past = time.time() - 120
            clock.setattr(time, "time", lambda: past)
        grant = issue_approval_grant(run, principal_id=owner_id, ttl_seconds=30)
    queued = runs.get(run.run_id)
    if change == "owner_transferred":
        with owner.factory.begin() as db:
            db.get(Tenant, 8).owner_user_id = successor.user_id
    elif change in {"parameters", "invalid"}:
        changed = {"entity": "customers", ("per_page" if change == "parameters" else "limit"): 1}
        queued.steps[0].params = changed.copy()
        queued.metadata["plan"]["nodes"][0]["params"] = changed.copy()
        runs.save(queued)

    expected = ManualApprovalRequired if change in {"none", "owner_transferred"} else ApprovalGrantError
    with pytest.raises(expected):
        approve_and_enqueue(
            runs, queue, run_id=run.run_id, token=grant["grant"], principal_id=owner_id,
            runtime_context={"source": "chat_approval_full_auto"},
            authenticated_actor_binding=owner.principal.actor_authorization,
        )
    worker = SQLAlchemyTaskExecutionRepository(session_factory=owner.factory)
    assert worker.claim("worker", run_id=run.run_id, lease_seconds=120) is None
    final = SQLAlchemyAgentRunRepository(session_factory=owner.factory).get(run.run_id)
    assert final.status == final.steps[0].status == "waiting_user"
    assert worker.get(run.run_id).state == "waiting_approval"
    assert not final.tool_calls and "approval_receipt" not in final.metadata
    assert "automatic_continuation" not in final.metadata.get("dispatch", {})
    assert not {"step.approved", "step.auto_approved", "tool.started"}.intersection(e.event_type for e in final.events)
