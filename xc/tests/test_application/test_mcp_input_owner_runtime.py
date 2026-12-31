"""Managed public-docs input uses real host SQL identities and a synthetic MCP wire server."""
import sys
from pathlib import Path

from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2
from app.application.capability_catalog import authorized_tool_specs
from app.application.tools.mcp import input_grants, registry
from app.db.models.user import Session as UserSession
from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope
from app.infrastructure.mcp.config import McpServerConfig
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_fixed_input_owner_discovery_call_and_immediate_revoke(trusted_actor, monkeypatch, tmp_path):
    # Approved fixed preset substituted only inside this test; no network or actual X account.
    fixture = Path(__file__).parents[1] / "fixtures" / "mcp_input_docs_fixture.py"
    fixed = McpServerConfig(
        name="aio-input-x-docs", command=sys.executable, args=(str(fixture),),
        allowed_tools=("search_x", "query_docs_filesystem_x"), read_only_tools=("search_x", "query_docs_filesystem_x"),
    )
    monkeypatch.setattr(input_grants, "managed_config", lambda: fixed)
    monkeypatch.setattr("app.node_role.company_platform_host", lambda: True)
    monkeypatch.setattr("app.node_role.passive_node_enabled", lambda: False)
    monkeypatch.setattr("app.application.desktop_admin_gate.is_desktop_runtime", lambda: False)
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_MCP_ENABLED", "1")
    config = tmp_path / "operator.json"
    config.write_text('{"servers":{}}')
    monkeypatch.setenv("XCAGI_MCP_SERVERS_FILE", str(config))
    actor = trusted_actor(tenant_id=7, role="admin", tier="admin")
    other = trusted_actor(tenant_id=8, role="user", tier="enterprise")
    with actor.factory.begin() as db:
        row = db.get(UserSession, actor.session_row_id)
        row.tenant_id = 7
        row.account_kind = "admin"
        row.market_is_admin = True
        row.market_user_id = 41
    monkeypatch.setenv("XCAGI_COMPANY_CRON_OPERATOR", f"7:{actor.user_id}")
    monkeypatch.setenv("XCAGI_COMPANY_READ_OPERATOR", f"7:{actor.user_id}")
    context = {**actor.context, "_actor_authorization": bind_agent_actor_scope(
        session_id=actor.session_id, user_id=str(actor.user_id),
    )}
    owner = input_grants.live_input_owner(context)
    assert owner == input_grants.InputOwner(actor.user_id, 41, 7)
    tool = input_grants.TOOL_ID
    registry.reset_mcp_cache_for_tests()
    try:
        assert not registry.call_mcp_tool(tool, "search_x", {"query": "before"}, runtime_context=context)["success"]
        with actor.factory.begin() as db:
            input_grants.write_grant(db, owner, expected_revision=0, active=True, employee_id="")
        specs = build_tool_specs_v2(tool_id=tool)
        own = authorized_tool_specs(context, specs=specs)
        assert set(own) == {(tool, "search_x"), (tool, "query_docs_filesystem_x")}
        assert not authorized_tool_specs(other.context, specs=specs)
        assert actor_tool_denial(tool, "search_x", {}, {}) is not None
        assert actor_tool_denial(tool, "search_x", other.context, {}) is not None
        assert actor_tool_denial(tool, "search_x", context, {}) is None
        assert not registry.call_mcp_tool(tool, "search_x", {"query": "other"}, runtime_context=other.context)["success"]
        result = registry.call_mcp_tool(tool, "search_x", {"query": "synthetic"}, runtime_context=context)
        assert result["success"] is True
        assert result["structuredContent"]["lookup"] == "synthetic"
        assert not registry.call_mcp_tool(tool, "unapproved_write", {"text": "no"}, runtime_context=context)["success"]
        assert not registry.call_mcp_tool(tool, "search_x", {"query": "no"}, runtime_context={**context, "employee_id": "other"})["success"]
        with actor.factory.begin() as db:
            input_grants.write_grant(db, owner, expected_revision=1, active=False, employee_id="")
        assert not authorized_tool_specs(context, specs=specs)
        assert not registry.call_mcp_tool(tool, "search_x", {"query": "after"}, runtime_context=context)["success"]
        assert actor_tool_denial(tool, "search_x", context, {}) is not None

        # Assign only a real owned profile whose synthetic installed pack explicitly declares
        # both original capabilities. The employee runtime scope is built by the same resolver.
        import json

        from app.application.employee_runtime import loader, tool_scope
        from app.db.models.ai_employee import AiEmployeeProfile

        employee = "docs-fixture-employee"
        pack_dir = tmp_path / "installed" / employee
        pack_dir.mkdir(parents=True)
        manifest_file = pack_dir / "manifest.json"
        manifest = {"id": employee, "name": employee, "tools": [f"{tool}.search_x", f"{tool}.query_docs_filesystem_x"]}
        manifest_file.write_text(json.dumps(manifest))
        monkeypatch.setattr(loader, "resolve_pack_dir", lambda name: pack_dir if name == employee else None)
        with actor.factory.begin() as db:
            db.add(AiEmployeeProfile(employee_id=employee, user_id=actor.user_id, owner_user_id=actor.user_id))
        assert input_grants.employee_declares_input(employee)
        config = loader.parse_employee_config_v2(manifest)
        allowed = tool_scope._explicit_allowlist(config, manifest)
        employee_context = {**context, "employee_id": employee, "employee_tool_allowlist": allowed}
        with actor.factory.begin() as db:
            input_grants.write_grant(db, owner, expected_revision=2, active=True, employee_id=employee)
        assert not authorized_tool_specs(context, specs=specs)
        assert set(authorized_tool_specs(employee_context, specs=specs)) == {
            (tool, "search_x"), (tool, "query_docs_filesystem_x"),
        }
        assert tool_scope.resolve_employee_tools(employee, manifest, config, employee_context)
        assert actor_tool_denial(tool, "search_x", employee_context, {}) is None
        result = registry.call_mcp_tool(tool, "search_x", {"query": "assigned"}, runtime_context=employee_context)
        assert result["success"] and result["structuredContent"]["lookup"] == "assigned"
        assert not registry.call_mcp_tool(tool, "search_x", {"query": "owner-only"}, runtime_context=context)["success"]
        manifest_file.write_text(json.dumps({**manifest, "tools": []}))
        assert not input_grants.employee_declares_input(employee)
        assert not registry.call_mcp_tool(tool, "search_x", {"query": "manifest revoked"}, runtime_context=employee_context)["success"]
        with actor.factory.begin() as db:
            input_grants.write_grant(db, owner, expected_revision=3, active=False, employee_id="")
        manifest_file.write_text(json.dumps(manifest))
        assert not authorized_tool_specs(employee_context, specs=specs)
    finally:
        registry.reset_mcp_cache_for_tests()


def test_stateless_managed_contract_and_final_authorization_block_wire_call():
    from app.infrastructure.mcp import client

    fixture = Path(__file__).parents[1] / "fixtures" / "mcp_input_docs_fixture.py"
    fixed = McpServerConfig(
        name="aio-input-x-docs", command=sys.executable, args=(str(fixture),),
        allowed_tools=("search_x",), read_only_tools=("search_x",),
    )
    actual = next(item for item in client.list_tools(fixed) if item.name == "search_x")
    known = client.contract_digest(actual)
    for digest, granted in (("0" * 64, True), (known, False)):
        result = client.call_tool(
            fixed, "search_x", {"query": "not allowed"}, expected_contract=digest,
            confirm_catalog_config=lambda: granted, retry_safe=False,
        )
        assert not result["success"]
        assert result["execution_status"] == "not_started"
        assert result["error_code"] == "mcp_session_catalog_changed"
    result = client.call_tool(
        fixed, "search_x", {"query": "valid"}, expected_contract=known,
        confirm_catalog_config=lambda: True, retry_safe=False,
    )
    assert result["success"] is True and result["structuredContent"]["lookup"] == "valid"
