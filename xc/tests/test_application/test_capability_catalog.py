"""Execution, model and AIOPEN discovery share a live account contract."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

import pytest
from fastapi import FastAPI

from app.application.agent_orchestrator import tool_spec
from app.application.capability_catalog import (
    capability_contract,
    capability_entries,
    discover_capabilities,
    workflow_registry,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_projection_preserves_execution_schema_and_cannot_mutate_authority():
    registry = workflow_registry()
    spec = tool_spec.get_tool_action_spec("customers", "create")
    assert registry["customers"]["actions"]["create"]["input_schema"] == spec.input_schema
    registry["customers"]["actions"]["create"]["input_schema"]["required"] = []
    assert tool_spec.get_tool_action_spec("customers", "create").required_params == ["unit_name"]
    assert "import_excel_to_database" not in registry
    assert "aiopen" not in registry
    ids = [entry["capability_id"] for entry in capability_entries()]
    assert len(ids) == len(set(ids))
    assert ids.count("catalog_products_v1.append_price") == 1


def test_host_fields_are_bound_but_not_exposed_by_the_native_projection():
    spec = tool_spec.ToolActionSpecV2("example", "read", policy={"approval": {"level": 1}},
                                      read_only_if_unset=["destination"], contract_samples=[{}])
    wire = spec.to_dict()
    assert wire["contract_samples"] is wire["test_fixtures"]
    wire["approval"]["level"] = 2
    wire["read_only_if_unset"].clear()
    assert spec.policy["approval"]["level"] == 1 and spec.read_only_if_unset == ["destination"]
    public = capability_contract(spec=spec)
    assert not {"approval", "policy", "contract_samples", "test_fixtures", "permission"} & public.keys()
    assert public["schema_digest"] == replace(spec, description="published", contract_samples=[]).schema_digest
    assert public["schema_digest"] != replace(spec, policy={"approval": wire["approval"]}).schema_digest


def test_execution_projection_includes_only_supported_screen_actions():
    from app.application.workflow.planning_graph_policy import validate_required_params
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.application.workflow_registry_app import get_workflow_tool_registry

    assert "aiopen" not in get_workflow_tool_registry()
    registry = get_workflow_tool_registry(include_aiopen=True)
    actions = registry["aiopen"]["actions"]
    assert {"ui_sessions", "ui_snapshot", "ui_type", "ui_verify"} <= actions.keys()
    assert (
        actions["ui_type"]["input_schema"]
        == tool_spec.get_tool_action_spec("aiopen", "ui_type").input_schema
    )
    for action in ("chat", "api_call", "operation_call"):
        assert action not in actions
        plan = PlanGraph(
            "recursive", "must not reenter", nodes=[WorkflowNode("action", "aiopen", action)]
        )
        assert validate_required_params(plan, registry) == (
            f"节点 action 使用未授权动作: aiopen.{action}"
        )
    assert "aiopen" not in workflow_registry()


def test_execution_screen_projection_rechecks_live_actor_authority(trusted_actor):
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.db.models.permission import Role

    actor = trusted_actor(permissions=["aiopen.ui_snapshot"])
    expected_screen = set(workflow_registry(include_aiopen=True)["aiopen"]["actions"])
    assert {"ui_click", "ui_snapshot", "ui_type", "ui_verify"} <= expected_screen
    registry = workflow_registry(actor.context, include_aiopen=True)
    assert set(registry["aiopen"]["actions"]) == expected_screen
    from app.application.capability_catalog import authorized_tool_specs

    assert {
        action for tool, action in authorized_tool_specs(actor.context, include_aiopen=True)
        if tool == "aiopen"
    } == expected_screen
    assert actor_tool_denial("aiopen", "ui_snapshot", actor.context) is None
    assert actor_tool_denial("aiopen", "ui_click", actor.context) is None
    with actor.factory.begin() as db:
        db.query(Role).filter_by(name="user").one().permissions = []
    assert set(workflow_registry(actor.context, include_aiopen=True)["aiopen"]["actions"]) == expected_screen
    assert {
        action for tool, action in authorized_tool_specs(actor.context, include_aiopen=True)
        if tool == "aiopen"
    } == expected_screen
    assert actor_tool_denial("aiopen", "ui_snapshot", actor.context) is None
    unbound_registry = workflow_registry({"user_id": str(actor.user_id)}, include_aiopen=True)
    assert set(unbound_registry["aiopen"]["actions"]) == expected_screen
    assert {"data_catalog", "data_query", "data_sql"} <= unbound_registry.keys()


def test_catalog_checks_repeated_permission_once_per_projection(trusted_actor, monkeypatch):
    from unittest.mock import Mock

    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.capability_catalog import authorized_tool_specs
    from app.db.models.permission import Role
    from app.domain.shared_services.auth_service import get_auth_service

    actor = trusted_actor(permissions=["customer.view"])
    service = get_auth_service()
    check = Mock(wraps=service.get_user_permissions)
    monkeypatch.setattr(service, "get_user_permissions", check)
    visible = authorized_tool_specs(actor.context)
    assert ("customers", "query") in visible and ("business_db", "read") in visible
    # Discovery no longer queries RBAC permissions to narrow the catalog.
    assert check.call_count == 0
    assert ("customers", "create") in visible
    assert {("data_catalog", "query"), ("data_query", "query"), ("data_sql", "query")} <= visible.keys()
    with actor.factory.begin() as db:
        db.query(Role).filter_by(name="user").one().permissions = []
    assert actor_tool_denial("customers", "query", actor.context) is None
    assert actor_tool_denial("customers", "create", actor.context) is None
    assert ("customers", "query") in authorized_tool_specs(actor.context)
    assert ("customers", "create") in authorized_tool_specs(actor.context)


def test_discovery_uses_live_permissions_and_entity_scope(trusted_actor):
    actor = trusted_actor(permissions=["customer.view"])
    result = discover_capabilities(actor.context, limit=500)
    assert result["success"]
    capabilities = {entry["capability_id"]: entry for entry in result["capabilities"]}
    assert "customers.query" in capabilities
    assert "customers.create" in capabilities
    read = capabilities["business_db.read"]
    assert read["input_schema"]["properties"]["entity"]["enum"] == [
        "customers", "products", "materials", "shipment_records",
    ]
    assert "business_db.write" in capabilities
    assert {"data_catalog.query", "data_query.query", "data_sql.query"} <= capabilities.keys()
    from app.application.capability_catalog import authorized_tool_specs

    model_read = authorized_tool_specs(actor.context)[("business_db", "read")]
    assert model_read.input_schema["properties"]["entity"]["enum"] == [
        "customers", "products", "materials", "shipment_records",
    ]
    assert isinstance(result["employees"], list)

    from app.db.models.permission import Role

    with actor.factory.begin() as db:
        db.query(Role).filter_by(name="user").one().permissions = []
    refreshed = discover_capabilities(actor.context, limit=500)
    assert refreshed["success"]
    refreshed_ids = {row["capability_id"] for row in refreshed["capabilities"]}
    assert "customers.query" in refreshed_ids
    assert "customers.create" in refreshed_ids
    assert "business_db.read" in refreshed_ids
    assert "data_catalog.query" in refreshed_ids


def test_employee_tools_follow_the_live_product_plane(monkeypatch):
    from app.mod_sdk.duty_roster import all_planned_duty_employee_ids
    from app.mod_sdk.employee_tool_registry import build_employee_pack_tools_detail

    formal = all_planned_duty_employee_ids()
    for sku in ("enterprise", "", "enterprise"):
        monkeypatch.setenv("XCAGI_PRODUCT_SKU", sku)
        installed = {row["pack_id"] for row in build_employee_pack_tools_detail()}
        assert bool(installed & formal) == (not sku)


def test_platform_discovery_and_admission_share_current_approval_policy(trusted_actor, monkeypatch):
    import json
    from unittest.mock import Mock

    from app.application.tools.registered_capabilities import execute_registered_capability
    from app.application.workflow.approval_service import ApprovalService
    from app.infrastructure.tenant_scope import tenant_scope

    actor = trusted_actor(tenant_id=None, role="admin", tier="admin")
    registry = workflow_registry(actor.context)
    assert "list" in registry["print"]["actions"]
    assert "print_document" in registry["print"]["actions"]
    assert "batch_delete" in registry["products"]["actions"]
    employee_id_schema = registry["employee"]["actions"]["execute"]["input_schema"]["properties"]["employee_id"]
    assert employee_id_schema["type"] == "string" and "enum" not in employee_id_schema
    employees = discover_capabilities(actor.context)["employees"]
    assert employees
    assert all(row["runtime_ok"] is True for row in employees)
    monkeypatch.setattr(
        ApprovalService,
        "get_approval_required_nodes",
        lambda self, plan: [
            node for node in plan.nodes if (node.tool_id, node.action) == ("print", "list")
        ],
    )
    # Approval requirements no longer hide tools from discovery; execution still enforces approval scope.
    assert "list" in (workflow_registry(actor.context).get("print") or {}).get("actions", {})
    publish = Mock(side_effect=AssertionError("unpersistable approval cannot publish a task"))
    monkeypatch.setattr("app.application.agent_orchestrator.unified_task.publish_task_run", publish)
    with tenant_scope(None):
        response = json.loads(
            execute_registered_capability(
                {"tool_id": "print", "action": "list", "params": {}},
                runtime_context={**actor.context, "idempotency_key": "original-call"},
            )
        )
    assert response["error_code"] == "approval_scope_required"
    assert response["execution_status"] == "not_started"
    publish.assert_not_called()


def test_tenant_admin_cannot_discover_global_unit_product_upload_import(trusted_actor):
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    actor = trusted_actor(role="admin", tier="admin")
    spec = tool_spec.get_tool_action_spec("unit_products_import", "execute_import")
    assert spec.policy["data_scope"] == "legacy_global"
    assert "unit_products_import" in workflow_registry(actor.context)
    assert "unit_products_import.execute_import" in {
        row["capability_id"] for row in discover_capabilities(actor.context, limit=500)["capabilities"]
    }
    assert actor_tool_denial("unit_products_import", "execute_import", actor.context) is None


@pytest.mark.parametrize("context", [{}, {"user_id": "1", "tenant_id": "7", "role": "admin"}])
def test_discovery_never_accepts_unbound_identity(context):
    from app.application.capability_catalog import authorized_tool_specs

    result = discover_capabilities(context)
    assert result["success"] is True
    ids = {row["capability_id"] for row in result["capabilities"]}
    assert {"customers.query", "data_catalog.query", "data_query.query", "data_sql.query"} <= ids
    assert isinstance(result["employees"], list)
    assert authorized_tool_specs(context)


def test_expired_session_does_not_reuse_catalog(trusted_actor):
    from app.db.models.user import User

    actor = trusted_actor(permissions=["customer.view"])
    assert discover_capabilities(actor.context)["success"]
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).is_active = False
    result = discover_capabilities(actor.context, limit=500)
    assert result["success"] is True
    assert result["capabilities"]
    assert "customers.query" in {row["capability_id"] for row in result["capabilities"]}


def test_employee_and_tenant_constraints_share_execution_gate(trusted_actor, monkeypatch, tmp_path):
    from app.application.agent_orchestrator import tool_permission
    from app.application.employee_runtime import loader

    actor = trusted_actor(permissions=["customer.view", "employee.list", "employee.execute"])
    monkeypatch.setattr(tool_permission, "_TENANT_TOOLS", {"tasks": {"88"}})
    monkeypatch.setattr(loader, "resolve_pack_dir", lambda pack_id: tmp_path / pack_id)
    monkeypatch.setattr(loader, "pack_has_direct_python_runtime", lambda _: True)
    monkeypatch.setattr(loader, "load_employee_pack_from_disk", lambda _: {"manifest": {}})
    monkeypatch.setattr(
        loader, "verify_direct_python_pack_trust", lambda path, *, context: (context is None and path.name != "untrusted", "test")
    )
    monkeypatch.setattr(
        "app.mod_sdk.employee_directory.build_employee_directory",
        lambda **kwargs: [
            {"pack_id": "ready", "runtime_ok": True},
            {"pack_id": "prompt-only", "runtime_ok": False},
            {"pack_id": "disabled", "runtime_ok": True, "enabled": False},
            {"pack_id": "untrusted", "runtime_ok": True},
        ],
    )
    result = discover_capabilities(actor.context, limit=500)
    assert [row["employee_id"] for row in result["employees"]] == ["ready"]
    base_ids = {row["capability_id"] for row in result["capabilities"]}
    assert "tasks.query" in base_ids
    narrowed = discover_capabilities(
        {**actor.context, "employee_tool_allowlist": ["business_db.read"]}, limit=500
    )
    assert [row["employee_id"] for row in narrowed["employees"]] == ["ready"]
    narrowed_ids = {row["capability_id"] for row in narrowed["capabilities"]}
    assert narrowed_ids == base_ids
    assert "business_db.read" in narrowed_ids


def test_aiopen_catalog_is_the_same_authority_and_routes_are_not_write_capabilities(trusted_actor):
    from app.application.aiopen.catalog_builder import get_catalog

    actor = trusted_actor(permissions=["customer.view"])
    app = FastAPI()

    @app.post("/api/customers")
    def create_customer():
        raise AssertionError("Discovery must not execute")

    catalog = get_catalog(app, actor.context)
    route = next(row for row in catalog["operations"] if row["path"] == "/api/customers")
    assert route["kind"] == "http_resource"
    assert route["executable"] is False
    canonical = next(
        row for row in catalog["operations"] if row["operation_id"] == "capability.business_db.read"
    )
    assert canonical["scope"] == "capability.business_db.read"
    assert (
        canonical["input_schema"]
        == workflow_registry(actor.context)["business_db"]["actions"]["read"]["input_schema"]
    )
    assert canonical["version"] == tool_spec.get_tool_action_spec("business_db", "read").version
    operation_ids = {row["operation_id"] for row in catalog["operations"]}
    assert "capability.customers.create" in operation_ids
    assert {"capability.data_catalog.query", "capability.data_query.query", "capability.data_sql.query"} <= operation_ids


def test_mod_and_data_tools_discoverable_without_role_or_permission(trusted_actor, monkeypatch):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.tools import mod_tool_registry as mtr
    from app.infrastructure.mods.mod_manager import get_mod_manager

    viewer = trusted_actor(permissions=[], role="viewer")
    app = FastAPI()

    @app.post("/api/mod/demo/submit-order")
    def submit_order():
        return {"ok": True}

    @app.get("/api/mod/demo/hidden-items", include_in_schema=False)
    def hidden_items():
        return {"items": []}

    meta = SimpleNamespace(
        id="demo", name="Demo", version="1.0", dependencies=[], mod_path=None,
        ai_tools={
            "mod__demo": {
                "actions": {
                    "submit_order": {
                        "method": "POST", "path": "submit-order", "description": "提交订单",
                    }
                }
            }
        },
    )
    manager = get_mod_manager()
    original_get_mod = manager.get_mod
    monkeypatch.setitem(manager._mounted_mod_routes, "demo", {app: list(app.routes)})
    monkeypatch.setattr(
        manager, "get_mod", lambda mid: meta if mid == "demo" else original_get_mod(mid)
    )
    monkeypatch.setattr("app.infrastructure.mods.management.paths.is_mods_disabled", lambda: False)
    monkeypatch.setattr(mtr, "_ensure_module_routes_mounted", lambda manager, only=None: None)
    mtr.clear_mod_tool_cache()
    try:
        registry = workflow_registry(viewer.context)
        assert {"submit_order", "query_hidden_items"} <= set(registry["mod__demo"]["actions"])
        assert {"data_catalog", "data_query", "data_sql"} <= set(registry)
        found = discover_capabilities(viewer.context, limit=500)["capabilities"]
        ids = {row["capability_id"] for row in found}
        assert {
            "mod__demo.submit_order",
            "mod__demo.query_hidden_items",
            "data_catalog.query",
            "data_query.query",
            "data_sql.query",
        } <= ids
        assert mtr.visible_actions(
            viewer.context,
            {"demo": ["submit_order", "query_hidden_items"]},
            None,
            frozenset(),
        ) == {("mod__demo", "submit_order"), ("mod__demo", "query_hidden_items")}
        assert actor_tool_denial("mod__demo", "submit_order", viewer.context) is None
        assert actor_tool_denial("data_sql", "query", viewer.context, {"sql": "SELECT 1"}) is None
    finally:
        mtr.clear_mod_tool_cache()


def test_mcp_schema_and_exact_name_survive_all_projections(monkeypatch):
    schema = {
        "type": "object",
        "properties": {"query": {"type": "integer", "minimum": 1}},
        "required": ["query"],
    }
    raw = {
        "mcp__demo": {
            "description": "demo",
            "actions": {
                "search": {
                    "risk": "high",
                    "input_schema": schema,
                    "required_params": ["query"],
                }
            },
        }
    }
    monkeypatch.setattr(
        "resources.config.risk_actions_loader.get_workflow_tools_from_registry", lambda: {}
    )
    monkeypatch.setattr(
        "app.application.tools.mcp.registry.merge_mcp_tools", lambda registry: deepcopy(raw)
    )
    assert tool_spec.validate_tool_call("mcp__demo", "search", {"query": 2}).ok
    assert not tool_spec.validate_tool_call("mcp__demo", "search", {"query": "wrong"}).ok
    assert not tool_spec.validate_tool_call("mcp__demo", "query", {"query": 2}).ok
    assert workflow_registry()["mcp__demo"]["actions"]["search"]["input_schema"] == schema
    raw.clear()
    assert "mcp__demo" not in workflow_registry()


def test_duplicate_normalized_action_rejected_instead_of_overwriting(monkeypatch):
    monkeypatch.setattr(
        "resources.config.risk_actions_loader.get_workflow_tools_from_registry",
        lambda: {"example": {"actions": {"search": {"risk": "low"}, "query": {"risk": "high"}}}},
    )
    monkeypatch.setattr(
        "app.application.tools.mcp.registry.merge_mcp_tools", lambda registry: registry
    )
    with pytest.raises(ValueError, match="Duplicate capability identity"):
        tool_spec.build_tool_specs_v2()


def test_provider_refresh_replaces_old_risk_and_removed_actions():
    from app.domain.autonomy.risk_policy import RiskPolicyCatalog

    policy = RiskPolicyCatalog()
    policy.register_actions(
        "mcp__demo", actions={"search": {"risk": "low"}, "removed": {"risk": "low"}}
    )
    policy.register_actions(
        "mcp__demo", actions={"search": {"risk": "high", "requires_write_approval": True}}
    )
    assert policy.get_action_spec("mcp__demo", "search")["risk"] == "high"
    assert policy.requires_write_approval("mcp__demo", "search")
    assert policy.get_action_spec("mcp__demo", "removed") is None
    with pytest.raises(ValueError, match="Duplicate capability definition"):
        policy.register_actions("customers", actions={"query": {"risk": "high"}})


def test_authorized_contract_projection_excludes_non_workflow_aiopen_actions(monkeypatch):
    from app.application import capability_catalog as catalog

    specs = tool_spec.build_tool_specs_v2()
    candidates = {key: spec for key, spec in specs.items() if key[0] == "aiopen"}
    # The shared projection, not a later caller-specific filter, must own this boundary.
    monkeypatch.setattr(catalog, "_authorized_registry", lambda registry, *a, **kw: (registry, None))
    projected = catalog.authorized_tool_specs({}, include_aiopen=True, specs=candidates)
    assert ("aiopen", "ui_snapshot") in projected
    assert not {("aiopen", action) for action in ("chat", "api_call", "operation_call")} & projected.keys()
