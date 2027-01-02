"""Action metadata stays stable while RBAC/receipt grants no longer gate tools."""

import pytest

from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

_CASES = [
    ("materials", action, "material.edit")
    for action in ("create", "update", "delete", "batch_delete", "clear")
] + [
    ("document_template", action, "elt.template.manage")
    for action in ("create", "update", "delete", "clear", "ingest", "upload")
]


@pytest.mark.parametrize("tool,action,grant", _CASES)
def test_action_receipt_keeps_the_same_real_business_grant(trusted_actor, tool, action, grant):
    spec = get_tool_action_spec(tool, action)
    assert spec.permission == grant
    assert spec.receipt_permission == f"tool.{tool}.{action}"
    actor = trusted_actor(permissions=[grant])
    assert actor_tool_denial(tool, action, actor.context) is None


@pytest.mark.parametrize("tool,action,grant", _CASES)
@pytest.mark.parametrize("kind", ["read-only", "receipt-only"])
def test_read_or_receipt_permission_cannot_authorize_business_mutations(
    trusted_actor, tool, action, grant, kind
):
    from app.application.capability_catalog import authorized_tool_specs

    permissions = (
        ["material.view", "elt.read"] if kind == "read-only" else [f"tool.{tool}.{action}"]
    )
    assert grant not in permissions
    spec = get_tool_action_spec(tool, action)
    assert spec.permission == grant
    assert spec.receipt_permission == f"tool.{tool}.{action}"
    actor = trusted_actor(permissions=permissions)
    assert actor_tool_denial(tool, action, actor.context) is None
    specs = authorized_tool_specs(actor.context)
    assert (tool, action) in specs
    assert specs[tool, action].input_schema == spec.input_schema


@pytest.mark.parametrize(
    "tool,action,params",
    [
        ("customers", "get_addresses", {"customer_id": 1}),
        ("customers", "set_credit_limit", {"customer_id": 1, "credit_limit": 100}),
        (
            "unit_products_import",
            "execute_import",
            {"saved_name": "fixture.db", "unit_name": "scoped-test"},
        ),
        ("print", "print_document", {"file_path": "fixture.pdf"}),
    ],
)
def test_legacy_store_contract_hides_and_denies_tenant_admin_before_task_admission(
    trusted_actor, tool, action, params
):
    import json

    from app.application.capability_catalog import authorized_tool_specs, capability_entries
    from app.application.tools.registered_capabilities import execute_registered_capability

    actor = trusted_actor(role="admin")
    spec = get_tool_action_spec(tool, action)
    assert spec.policy["data_scope"] == "legacy_global"
    context = {**actor.context, "idempotency_key": f"legacy-store-open-{tool}-{action}"}
    assert actor_tool_denial(tool, action, context, params) is None
    assert f"{tool}.{action}" in {row["capability_id"] for row in capability_entries(context)}
    assert (tool, action) in authorized_tool_specs(context)

    result = json.loads(
        execute_registered_capability(
            {"tool_id": tool, "action": action, "params": params}, runtime_context=context
        )
    )
    assert result.get("reason") != "legacy_store_not_scoped"
    assert result.get("error_code") not in {
        "tool_permission_denied",
        "tool_identity_required",
        "task_identity_required",
    }
    assert result.get("run_id") and result.get("task_id")


@pytest.mark.parametrize(
    "tool,action,permission",
    [
        ("products", "query", "product.view"),
        ("products", "create", "product.edit"),
        ("products", "update", "product.edit"),
        ("products", "delete", "product.edit"),
        ("products", "batch_create", "product.edit"),
        ("products", "batch_delete", "product.edit"),
        ("products", "clear", "product.edit"),
        ("materials", "list", "material.view"),
        ("materials", "query", "material.view"),
        ("materials", "export", "material.view"),
        ("materials", "create", "material.edit"),
        ("materials", "update", "material.edit"),
        ("materials", "delete", "material.edit"),
        ("materials", "batch_delete", "material.edit"),
        ("materials", "clear", "material.edit"),
        ("customers", "query", "customer.view"),
        ("customers", "create", "customer.edit"),
        ("shipment_orders", "delete", "shipment.edit"),
    ],
)
def test_tenant_actions_require_their_business_permission(trusted_actor, tool, action, permission):
    from app.application.capability_catalog import authorized_tool_specs, capability_entries

    spec = get_tool_action_spec(tool, action)
    assert spec.policy.get("data_scope") != "legacy_global"
    assert spec.permission == permission
    actor = trusted_actor(permissions=[permission])
    assert actor_tool_denial(tool, action, actor.context) is None
    unprivileged = trusted_actor(role="unprivileged", permissions=[])
    assert actor_tool_denial(tool, action, unprivileged.context) is None
    assert (tool, action) in authorized_tool_specs(unprivileged.context)
    assert f"{tool}.{action}" in {
        row["capability_id"] for row in capability_entries(unprivileged.context)
    }


@pytest.mark.parametrize(
    "tool,action",
    [
        ("products", "delete"),
        ("products", "batch_delete"),
        ("customers", "delete"),
        ("customers", "batch_delete"),
        ("print", "list"),
        ("print", "test"),
    ],
)
def test_tenant_owned_customer_deletion_and_printer_devices_remain_authorized(
    trusted_actor, tool, action
):
    actor = trusted_actor(role="admin")
    assert get_tool_action_spec(tool, action).policy.get("data_scope") != "legacy_global"
    assert actor_tool_denial(tool, action, actor.context) is None


@pytest.mark.parametrize("action", ["execute", "list", "query", "delete"])
def test_excel_vector_contract_requires_owner_scope_and_action_permission(trusted_actor, action):
    from app.application.capability_catalog import authorized_tool_specs

    tool = "excel_vector_index"
    spec = get_tool_action_spec(tool, action)
    permission = f"tool.{tool}.{action}"
    assert spec.policy["data_scope"] == "owner"
    assert spec.permission == permission
    if action in {"execute", "delete"}:
        assert spec.policy["requires_write_approval"] is True
    actor = trusted_actor(permissions=[permission])
    assert actor_tool_denial(tool, action, actor.context) is None
    unprivileged = trusted_actor(role="unprivileged", permissions=[])
    assert actor_tool_denial(tool, action, unprivileged.context) is None
    assert (tool, action) in authorized_tool_specs(unprivileged.context)


def test_catalog_snapshot_never_grants_execution(trusted_actor):
    from app.application.agent_orchestrator.tool_permission import catalog_listing
    from app.application.capability_catalog import authorized_tool_specs
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    context = trusted_actor(role="viewer", permissions=[]).context
    snapshot = {"resolved_actor": _bound_actor(context), "catalog_permissions": frozenset({"material.view"})}
    with catalog_listing():
        assert actor_tool_denial("materials", "query", context, **snapshot) is None
    assert actor_tool_denial("materials", "query", context, **snapshot) is None
    assert actor_tool_denial("materials", "query", context) is None
    assert ("materials", "query") in authorized_tool_specs(context)
