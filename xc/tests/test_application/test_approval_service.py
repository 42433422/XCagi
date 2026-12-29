"""Tests for app.application.workflow.approval_service — coverage ramp."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError

from app.application.workflow.approval_service import (
    ApprovalService,
    get_approval_service,
    process_approval_timeouts,
    reload_approval_service,
)
from app.application.workflow.workflow_types import (
    ApprovalRequest,
    ApprovalStatus,
    PlanGraph,
    WorkflowNode,
)


def _make_node(
    node_id: str = "n1",
    tool_id: str = "shipment_generate",
    action: str = "execute",
    params: dict | None = None,
) -> WorkflowNode:
    return WorkflowNode(
        node_id=node_id,
        tool_id=tool_id,
        action=action,
        params=params or {},
    )


def _make_plan(nodes: list[WorkflowNode] | None = None) -> PlanGraph:
    return PlanGraph(
        plan_id="plan-1",
        intent="test",
        nodes=nodes or [_make_node()],
    )


def test_empty_plan_is_rejected_without_creating_an_approval():
    from app.application.workflow.approval_policy import WorkflowApprovalPolicy

    service = MagicMock()
    decision = WorkflowApprovalPolicy(approval_service=service).evaluate_plan(
        PlanGraph(plan_id="empty", intent="test", nodes=[])
    )
    assert decision.risk_decision.to_dict()["risk_level"] == "high"
    assert decision.risk_decision.allowed is False
    service.create_approval_request.assert_not_called()


def test_denied_nodes_never_request_approval_and_missing_ids_never_count_as_pending():
    from app.application.workflow.approval_policy import WorkflowApprovalPolicy
    from app.domain.autonomy.risk_types import RiskDecision

    gate, service = MagicMock(), MagicMock()
    plan = _make_plan([_make_node(i) for i in ("allow", "deny", "missing", "pending")])
    gate.evaluate.return_value = RiskDecision(
        True, "review", ["deny", "missing", "pending"], denied_nodes=["deny"]
    )
    service.create_approval_request.side_effect = [MagicMock(request_id=""), MagicMock(request_id="r")]
    decision = WorkflowApprovalPolicy(gate, service, require_persistence=True).evaluate_plan(plan)
    calls = service.create_approval_request.call_args_list
    assert [call.kwargs["node"].node_id for call in calls] == ["missing", "pending"]
    assert all(call.kwargs["require_persistence"] for call in calls)
    assert decision.pending_approval and decision.any_rejected and not decision.all_approved
    assert decision.approval_request_ids == ["r"]
    assert [row["rejected"] for row in decision.to_dict()["node_decisions"]] == [None, True, True, None]


class TestCheckNodeRequiresApproval:
    def test_disabled_config(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=False)
        node = _make_node()
        assert svc.check_node_requires_approval(node) is False

    @pytest.mark.parametrize(("trigger", "params", "expected"), [
        ("always", {}, True), ("never", {}, False),
        ("conditional", {"amount": 100}, True), ("conditional", {"amount": 50}, False),
    ])
    def test_configured_trigger(self, trigger, params, expected):
        svc = ApprovalService()
        rule = {"tool_id": "shipment_generate", "action": "execute", "trigger": trigger}
        if trigger == "conditional":
            rule["conditions"] = {"amount": 100}
        svc._config = MagicMock(enabled=True, rules=[rule])
        assert svc.check_node_requires_approval(_make_node(params=params)) is expected

    def test_business_db_interactive_write_requires_approval(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True, rules=[])
        node = _make_node(tool_id="business_db", action="write")
        assert svc.check_node_requires_approval(node) is True

    @pytest.mark.parametrize("declared_risk", ["low", "high"])
    def test_database_restore_requires_durable_approval_even_if_planner_downgrades(
        self, declared_risk
    ):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True, rules=[])
        node = _make_node(
            tool_id="system_maintenance",
            action="restore_database",
            params={"backup_file": "snapshot.bak"},
        )
        node.risk = declared_risk
        assert svc.check_node_requires_approval(node) is True
        assert svc.get_approval_required_nodes(_make_plan([node])) == [node]

    def test_no_matching_rule(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True)
        svc._config.rules = [{"tool_id": "other_tool", "action": "execute", "trigger": "always"}]
        node = _make_node(tool_id="shipment_generate")
        assert svc.check_node_requires_approval(node) is False


class TestEvaluateConditions:
    @pytest.mark.parametrize(("conditions", "params", "expected"), [
        ({}, {}, False),
        ({"amount": 100}, {"amount": 100}, True),
        ({"amount": 100}, {"amount": 50}, False),
        ({"amount": 100}, {}, False),
        ({"amount": 100}, {"amount": None}, False),
        ({"name": {"op": "contains", "value": "world"}}, {"name": "hello world"}, True),
        ({"name": {"op": "contains", "value": "world"}}, {"name": "hello"}, False),
    ])
    def test_fields(self, conditions, params, expected):
        assert ApprovalService()._evaluate_conditions(conditions, _make_node(params=params)) is expected

    @pytest.mark.parametrize(("op", "outcomes"), [
        ("gt", (False, False, True)), ("gte", (False, True, True)),
        ("lt", (True, False, False)), ("lte", (True, True, False)),
        ("neq", (True, False, True)), ("eq", (False, True, False)),
    ])
    @pytest.mark.parametrize(("index", "amount"), list(enumerate([50, 100, 150])))
    def test_comparison(self, op, outcomes, index, amount):
        conditions = {"amount": {"op": op, "value": 100}}
        node = _make_node(params={"amount": amount})
        assert ApprovalService()._evaluate_conditions(conditions, node) is outcomes[index]

    @pytest.mark.parametrize(("amount", "kind", "expected"), [
        (150, "urgent", True), (50, "urgent", False), (150, "normal", False),
    ])
    def test_multiple_conditions(self, amount, kind, expected):
        conditions = {"amount": {"op": "gt", "value": 100}, "type": "urgent"}
        node = _make_node(params={"amount": amount, "type": kind})
        assert ApprovalService()._evaluate_conditions(conditions, node) is expected


class TestGetApprovalRequiredNodes:
    def test_disabled(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=False)
        plan = _make_plan([_make_node(), _make_node(node_id="n2", tool_id="other")])
        assert svc.get_approval_required_nodes(plan) == []

    def test_some_nodes_require_approval(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True)
        svc._config.rules = [
            {"tool_id": "shipment_generate", "action": "execute", "trigger": "always"}
        ]
        plan = _make_plan(
            [
                _make_node(tool_id="shipment_generate"),
                _make_node(node_id="n2", tool_id="other"),
            ]
        )
        result = svc.get_approval_required_nodes(plan)
        assert len(result) == 1
        assert result[0].tool_id == "shipment_generate"


class TestApprovalRequestLifecycle:
    def test_create_request(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True)
        node = _make_node()
        req = svc.create_approval_request("plan-1", node)
        assert req.request_id is not None
        assert req.status == ApprovalStatus.PENDING
        assert req.tool_id == "shipment_generate"

    def test_create_request_with_plan(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True)
        node = _make_node()
        plan = _make_plan()
        with patch.object(svc, "_persist_request_to_db"):
            req = svc.create_approval_request("plan-1", node, plan=plan)
        assert svc.get_pending_workflow(req.request_id) is not None

    @pytest.mark.parametrize("action", ["approve", "reject", "cancel"])
    def test_nonexistent_request(self, action):
        assert getattr(ApprovalService(), action)("nonexistent") is False

    @pytest.mark.parametrize(("action", "status"), [
        ("approve", ApprovalStatus.APPROVED),
        ("reject", ApprovalStatus.REJECTED),
        ("cancel", ApprovalStatus.CANCELLED),
    ])
    def test_decision(self, pending, action, status):
        svc, req = pending
        args = ["bad"] if action == "reject" else []
        assert getattr(svc, action)(req.request_id, *args) is True
        assert req.status == status
        if action == "reject":
            assert req.approver_comment == "bad" and req.rejected_at is not None
        if action == "approve":
            assert req.approved_at is not None

    @pytest.mark.parametrize("action", ["approve", "reject", "cancel"])
    @pytest.mark.parametrize("repeat", ["approve", "reject"])
    def test_repeat_decision(self, pending, action, repeat):
        svc, req = pending
        getattr(svc, action)(req.request_id)
        before = vars(req).copy()
        assert getattr(svc, repeat)(req.request_id) is False
        assert vars(req) == before


@pytest.fixture
def pending():
    svc = ApprovalService()
    svc._config = MagicMock(enabled=True)
    with patch.object(svc, "_persist_request_to_db"):
        return svc, svc.create_approval_request("plan-1", _make_node())


class TestApprovalQueryMethods:
    def test_get_pending_request(self, pending):
        svc, req = pending
        assert svc.get_pending_request(req.request_id) is req

    def test_get_pending_request_not_found(self):
        svc = ApprovalService()
        assert svc.get_pending_request("nonexistent") is None

    def test_get_pending_request_by_plan(self, pending):
        svc, req = pending
        assert svc.get_pending_request_by_plan("plan-1") is req

    def test_get_pending_request_by_plan_not_found(self):
        svc = ApprovalService()
        assert svc.get_pending_request_by_plan("nonexistent") is None

    def test_is_approved(self, pending):
        svc, req = pending
        assert svc.is_approved("plan-1") is False
        svc.approve(req.request_id)
        # fail-closed：审批通过（status=APPROVED）后，is_approved 应返回 True。
        assert svc.is_approved("plan-1") is True

    def test_is_approved_wrong_plan(self, pending):
        svc, req = pending
        svc.approve(req.request_id)
        # 属于 plan-1 的请求不应导致 plan-2 被判定为已批准。
        assert svc.is_approved("plan-2") is False

    def test_is_rejected(self, pending):
        svc, req = pending
        svc.reject(req.request_id)
        # fail-closed：审批拒绝（status=REJECTED）后，is_rejected 应返回 True。
        assert svc.is_rejected("plan-1") is True

    def test_get_pending_approval_info(self, pending):
        svc, req = pending
        info = svc.get_pending_approval_info("plan-1")
        assert info is not None
        assert info["request_id"] == req.request_id
        assert info["status"] == "pending"

    def test_get_pending_approval_info_not_found(self):
        svc = ApprovalService()
        assert svc.get_pending_approval_info("nonexistent") is None


class TestApprovalWorkflowManagement:
    def test_remove_pending_workflow(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True)
        node = _make_node()
        plan = _make_plan()
        with patch.object(svc, "_persist_request_to_db"):
            req = svc.create_approval_request("plan-1", node, plan=plan)
        removed = svc.remove_pending_workflow(req.request_id)
        assert removed is not None
        assert svc.get_pending_workflow(req.request_id) is None

    def test_remove_nonexistent_workflow(self):
        svc = ApprovalService()
        assert svc.remove_pending_workflow("nonexistent") is None


def test_ai_workflow_approval_persists_valid_actor_flow_and_audit(monkeypatch, tmp_path):
    db_file = tmp_path / "approval-persistence.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")

    from sqlalchemy import text

    import app.db as db_mod
    from app.db.db_base import Base
    from app.db.models.approval import (
        ApprovalFlow,
        ApprovalFlowNode,
        ApprovalRecord,
    )
    from app.db.models.approval import (
        ApprovalRequest as ApprovalRequestModel,
    )
    from app.db.models.user import User
    from app.db.session import get_db

    tables = [
        User.__table__,
        ApprovalFlow.__table__,
        ApprovalFlowNode.__table__,
        ApprovalRequestModel.__table__,
        ApprovalRecord.__table__,
    ]
    db_mod.dispose_and_recreate_engine()
    Base.metadata.create_all(db_mod.engine, tables=tables)
    with db_mod.engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE ai_action_audit ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "created_at TEXT NOT NULL DEFAULT (datetime('now')), "
                "actor TEXT, action TEXT NOT NULL, payload TEXT)"
            )
        )
    try:
        with get_db() as db:
            user = User(
                username="crud-approver",
                password="test-only",
                display_name="CRUD 审批人",
                role="user",
                is_active=True,
            )
            db.add(user)
            db.flush()
            user_id = user.id

        svc = ApprovalService()
        node = _make_node(
            tool_id="business_db",
            action="write",
            params={
                "entity": "products",
                "operation": "create",
                "payload": {"product_name": "CHATCRUD-TEST"},
            },
        )
        plan = _make_plan([node])
        request = svc.create_approval_request(
            "plan-crud",
            node,
            runtime_context={"user_id": str(user_id)},
            plan=plan,
            require_persistence=True,
        )
        metadata = svc.get_request_metadata(request.request_id)
        assert metadata is not None
        assert metadata["applicant_id"] == user_id
        assert f"request_no={request.request_id}" in metadata["approval_path"]
        assert svc.attach_pending_agent_run(
            request.request_id,
            agent_run_id="run-crud-1",
            approved_step_id=node.node_id,
        )

        with get_db() as db:
            persisted = (
                db.query(ApprovalRequestModel)
                .filter(ApprovalRequestModel.request_no == request.request_id)
                .one()
            )
            assert persisted.flow_id > 0
            assert persisted.applicant_id == user_id
            assert persisted.current_node_id is None
            assert persisted.status == "pending"
            business_data = json.loads(persisted.business_data)
            assert business_data["agent_run_id"] == "run-crud-1"
            assert business_data["approved_step_id"] == node.node_id
            assert persisted.flow.flow_key == "ai-workflow-interactive"
            assert len(persisted.flow.nodes) == 1
            audit = db.execute(
                text(
                    "SELECT actor, action FROM ai_action_audit "
                    "WHERE action = 'approval.submit_ai_workflow'"
                )
            ).one()
            assert audit.actor == str(user_id)

        missing_actor_svc = ApprovalService()
        with pytest.raises(RuntimeError, match="未能持久化"):
            missing_actor_svc.create_approval_request(
                "plan-missing-actor",
                node,
                runtime_context={"user_id": "unknown-user"},
                plan=plan,
                require_persistence=True,
            )
        assert missing_actor_svc._pending_requests == {}
        assert missing_actor_svc._pending_workflows == {}
    finally:
        Base.metadata.drop_all(db_mod.engine, tables=list(reversed(tables)))
        db_mod.dispose_and_recreate_engine()


class TestApprovalServiceReloadConfig:
    @patch("app.application.workflow.approval_service.reload_approval_config")
    def test_reload_config(self, mock_reload):
        mock_reload.return_value = MagicMock(enabled=True)
        svc = ApprovalService()
        svc.reload_config()
        mock_reload.assert_called_once()


# ---------------------------------------------------------------------------
# Module-level functions
# ---------------------------------------------------------------------------
class TestModuleLevelFunctions:
    @patch("app.application.workflow.approval_service._approval_service", None)
    @patch("app.application.workflow.approval_service.ApprovalService")
    def test_get_approval_service_creates_instance(self, mock_cls):
        mock_instance = MagicMock()
        mock_cls.return_value = mock_instance
        # Reset module global
        import app.application.workflow.approval_service as mod

        mod._approval_service = None
        result = get_approval_service()
        assert result is mock_instance

    @patch("app.application.workflow.approval_service._approval_service")
    def test_get_approval_service_returns_existing(self, mock_svc):
        import app.application.workflow.approval_service as mod

        mod._approval_service = mock_svc
        result = get_approval_service()
        assert result is mock_svc

    @patch("app.db.session.get_db")
    def test_process_approval_timeouts_db_error(self, mock_get_db):
        mock_get_db.side_effect = OperationalError(None, None, OSError("db error"))
        result = process_approval_timeouts()
        assert result["success"] is False

    @patch("app.db.session.get_db")
    def test_process_approval_timeouts_no_expired(self, mock_get_db):
        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)
        mock_db.query.return_value.filter.return_value.all.return_value = []
        mock_get_db.return_value = mock_db
        result = process_approval_timeouts()
        assert result["success"] is True
        assert result["processed"] == 0

    @patch("app.application.workflow.approval_service._approval_service")
    def test_reload_approval_service(self, mock_svc):
        import app.application.workflow.approval_service as mod

        mod._approval_service = mock_svc
        result = reload_approval_service()
        mock_svc.reload_config.assert_called_once()
        assert result is mock_svc


class TestIsApprovalEnabled:
    def test_enabled(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=True)
        assert svc.is_approval_enabled() is True

    def test_disabled(self):
        svc = ApprovalService()
        svc._config = MagicMock(enabled=False)
        assert svc.is_approval_enabled() is False


def test_timeout_observation_preserves_original_persisted_approval_identity():
    from types import SimpleNamespace

    row = SimpleNamespace(
        id=23,
        tenant_id=7,
        flow_id=2,
        applicant_id=3,
        request_no="approval-1",
        current_node_id=None,
    )
    db = MagicMock()
    db.__enter__.return_value = db
    db.query.return_value.filter.return_value.all.return_value = [row]
    db.query.return_value.filter.return_value.first.return_value = None

    def observe(*args, **kwargs):
        db.commit.assert_called_once()
        assert args == ("rejected",)
        assert kwargs["approval_id"] == 23
        assert kwargs["persisted_identity"]["approval_row_id"] == "23"
        assert kwargs["persisted_identity"]["approval_request_no"] == "approval-1"
        assert kwargs["persisted_identity"]["tenant_id"] == "7"
        assert kwargs["persisted_identity"]["flow_id"] == "2"

    with (
        patch("app.db.session.get_db", return_value=db),
        patch(
            "app.neuro_bus.application_neuro_bridge.neuro_notify_approval_changed",
            side_effect=observe,
        ) as notify,
    ):
        result = process_approval_timeouts()
    assert result["success"] is True
    assert result["processed"] == 1
    assert result["results"][0]["request_id"] == 23
    notify.assert_called_once()


@pytest.mark.parametrize(
    ("configured", "actual", "status"),
    [
        ("notify", "auto_reject", "rejected"),
        ("escalate", "auto_reject", "rejected"),
        ("unknown", "auto_reject", "rejected"),
        ("auto_reject", "auto_reject", "rejected"),
        ("auto_approve", "auto_approve", "approved"),
    ],
)
def test_timeout_receipt_reports_actual_action(configured, actual, status):
    from types import SimpleNamespace

    from app.db.models.approval import ApprovalStatus as PersistedStatus

    row = SimpleNamespace(
        id=23,
        tenant_id=7,
        flow_id=2,
        applicant_id=3,
        request_no="approval-1",
        current_node_id=5,
    )
    node = SimpleNamespace(id=5, timeout_action=configured)
    db = MagicMock()
    db.__enter__.return_value = db
    db.query.return_value.filter.return_value.all.return_value = [row]
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(nodes=[node])

    def observe(*args, **kwargs):
        db.commit.assert_called_once()
        assert args == (status,)
        assert kwargs["approval_id"] == row.id
        assert kwargs["persisted_identity"]["tenant_id"] == "7"

    with (
        patch("app.db.session.get_db", return_value=db),
        patch(
            "app.neuro_bus.application_neuro_bridge.neuro_notify_approval_changed",
            side_effect=observe,
        ) as notify,
    ):
        result = process_approval_timeouts()

    assert result["success"] and result["processed"] == 1
    receipt = result["results"][0]
    assert receipt["action"] == actual
    assert receipt["request_id"] == row.id
    assert row.status == (
        PersistedStatus.APPROVED if status == "approved" else PersistedStatus.REJECTED
    )
    assert node.timeout_action == configured
    if configured != actual:
        assert receipt["configured_action"] == configured
        assert receipt["fallback_reason"] == "unsupported_timeout_action"
        assert "未实现" in receipt["note"]
    else:
        assert "configured_action" not in receipt
        assert "fallback_reason" not in receipt
    notify.assert_called_once()
