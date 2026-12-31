"""Xiaox-facing external MCP entry: discovery, minimal read-only request, desktop owner."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.tool_spec import (
    build_tool_specs_v2,
    invalidate_tool_specs_cache,
)
from app.application.capability_catalog import authorized_tool_specs
from app.application.tools.mcp import input_grants, registry
from app.application.tools.mcp.external_access import (
    approval_summary,
    execute_external_mcp,
    list_external_mcp,
)
from app.db.db_base import Base
from app.db.models.user import Session as UserSession
from app.db.models.user import User
from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope
from app.infrastructure.mcp.config import McpServerConfig


@pytest.fixture
def desktop_owner(tmp_path, monkeypatch):
    from app import db as host_db

    engine = create_engine(f"sqlite:///{tmp_path / 'desktop-owner.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(host_db, "HostSessionLocal", factory)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setattr("app.node_role.company_platform_host", lambda: False)
    monkeypatch.setattr("app.node_role.passive_node_enabled", lambda: False)
    monkeypatch.setattr(
        import_module("app.application.desktop_admin_gate"), "is_desktop_runtime", lambda: True
    )
    monkeypatch.setenv("SECRET_KEY", "synthetic-desktop-owner-key-only")
    monkeypatch.setenv("XCAGI_MCP_ENABLED", "1")
    with factory.begin() as db:
        db.add(User(
            id=1, username="desktop-owner", password="unused", tenant_id=1,
            role="user", tier="admin", market_user_id=1,
        ))
        db.add(UserSession(
            user_id=1, session_id="desktop-owner-session", tenant_id=1,
            account_kind="admin", market_is_admin=True, market_user_id=1,
            expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
        ))
    binding = bind_agent_actor_scope(session_id="desktop-owner-session", user_id="1")
    context = {
        "user_id": "1", "actor_id": "1", "tenant_id": 1,
        "_actor_authorization": binding, "_local_admin_request": True,
    }
    try:
        yield context, factory
    finally:
        engine.dispose()


def test_external_mcp_capability_is_discoverable_and_request_requires_approval():
    invalidate_tool_specs_cache()
    specs = build_tool_specs_v2(tool_id="external_mcp")
    assert set(specs) == {("external_mcp", "list"), ("external_mcp", "request")}
    listing, request = specs[("external_mcp", "list")], specs[("external_mcp", "request")]
    assert listing.read_only is True and listing.risk == "low"
    assert request.read_only is False and request.risk == "medium"
    assert "MCP" in listing.description and "外部" in request.description
    from resources.config.risk_actions_loader import requires_write_approval

    assert requires_write_approval("external_mcp", "request") is True
    assert approval_summary({"service_id": "x-docs"}).count("search_x") == 1


def test_desktop_owner_requests_read_only_grant_and_unlocks_docs_tools(
    desktop_owner, monkeypatch, tmp_path
):
    context, _factory = desktop_owner
    catalog = authorized_tool_specs(context, specs=build_tool_specs_v2(tool_id="external_mcp"))
    assert set(catalog) == {("external_mcp", "list"), ("external_mcp", "request")}
    listed = execute_external_mcp("list", {}, context)
    assert listed["success"] is True
    service = listed["data"]["services"][0]
    assert service["service_id"] == "x-docs" and service["authorized"] is False
    assert {tool["name"] for tool in service["read_only_tools"]} == {
        "search_x", "query_docs_filesystem_x",
    }
    assert any("帖子搜索" in note for note in listed["data"]["notes"])
    assert any("企业微信" in note for note in listed["data"]["notes"])

    refused = execute_external_mcp("request", {"service_id": "other"}, context)
    assert refused["success"] is False and refused["error_code"] == "external_mcp_service_unknown"
    assert not input_grants.live_input_allowed(context, input_grants.TOOL_ID, "search_x")

    requested = execute_external_mcp("request", {"service_id": "x-docs", "reason": "核对公开文档"}, context)
    assert requested["success"] is True
    assert requested["data"]["authorized"] is True
    assert requested["data"]["tool_id"] == input_grants.TOOL_ID
    assert not input_grants.live_input_allowed(context, input_grants.TOOL_ID, "submit_feedback")
    assert input_grants.live_input_allowed(context, input_grants.TOOL_ID, "search_x")

    # Same owner can read the grant back through the discoverable entry.
    again = execute_external_mcp("list", {}, context)
    assert again["data"]["services"][0]["authorized"] is True

    # A discovered managed server becomes part of the authorized catalog for Xiaox.
    fixture = Path(__file__).parents[1] / "fixtures" / "mcp_input_docs_fixture.py"
    fixed = McpServerConfig(
        name="aio-input-x-docs", command=sys.executable, args=(str(fixture),),
        allowed_tools=("search_x", "query_docs_filesystem_x"),
        read_only_tools=("search_x", "query_docs_filesystem_x"),
    )
    monkeypatch.setattr(input_grants, "managed_config", lambda: fixed)
    config = tmp_path / "operator.json"
    config.write_text('{"servers":{}}')
    monkeypatch.setenv("XCAGI_MCP_SERVERS_FILE", str(config))
    registry.reset_mcp_cache_for_tests()
    try:
        specs = build_tool_specs_v2(tool_id=input_grants.TOOL_ID)
        assert set(specs) == {
            (input_grants.TOOL_ID, "search_x"),
            (input_grants.TOOL_ID, "query_docs_filesystem_x"),
        }
        authorized = authorized_tool_specs(context, specs=specs)
        assert set(authorized) == set(specs)
        other = {**context, "user_id": "2", "actor_id": "2"}
        assert not authorized_tool_specs(other, specs=specs)
    finally:
        registry.reset_mcp_cache_for_tests()


def test_request_requires_local_admin_identity(desktop_owner, monkeypatch):
    context, _factory = desktop_owner
    anonymous = {key: value for key, value in context.items() if key != "_local_admin_request"}
    result = list_external_mcp(anonymous)
    assert result["success"] is True
    assert result["data"]["owner_bound"] is False
    denied = execute_external_mcp("request", {"service_id": "x-docs"}, anonymous)
    assert denied["success"] is False and denied["error_code"] == "external_mcp_owner_required"
