"""Xiaox-facing external MCP entry: discovery, minimal read-only request, desktop owner."""

from __future__ import annotations

import json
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
    assert set(specs) == {("external_mcp", k) for k in ("list", "discover", "probe", "read", "document", "request")}
    listing, request = specs[("external_mcp", "list")], specs[("external_mcp", "request")]
    for action in ("list", "discover", "probe", "read", "document"):
        spec = specs[("external_mcp", action)]
        assert spec.read_only is True and spec.risk == "low"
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
    assert set(catalog) == {("external_mcp", k) for k in ("list", "discover", "probe", "read", "document", "request")}
    listed = execute_external_mcp("list", {}, context)
    assert listed["success"] is True
    assert all(step in listed["data"]["next_step"] for step in ("internet_search", "external_mcp.probe", "external_mcp.read"))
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


def _operator_env(monkeypatch, tmp_path, servers: dict) -> Path:
    config = tmp_path / "operator-mcp-servers.json"
    config.write_text(json.dumps({"servers": servers}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("XCAGI_MCP_SERVERS_FILE", str(config))
    monkeypatch.setenv("XCAGI_MCP_ENABLED", "1")
    invalidate_tool_specs_cache()
    registry.reset_mcp_cache_for_tests()
    return config


@pytest.fixture
def clean_operator_env(monkeypatch, tmp_path):
    config = _operator_env(monkeypatch, tmp_path, {})
    try:
        yield config, monkeypatch
    finally:
        registry.reset_mcp_cache_for_tests()
        invalidate_tool_specs_cache()


def test_operator_configured_services_listed_with_query_and_no_secret_leak(clean_operator_env, desktop_owner):
    _config, monkeypatch = clean_operator_env
    context, _factory = desktop_owner
    secret = "synthetic-apikey-secret-998877"
    _operator_env(monkeypatch, Path(_config).parent, {
        "partner-docs": {
            "transport": "http",
            "url": f"https://mcp.invalid.example/mcp?apikey={secret}",
            "title": "伙伴云文档",
            "provider": "PartnerDocs",
            "documentation": "https://docs.example.invalid/mcp",
            "keywords": ["伙伴云", "partner"],
            "read_only_tools": ["read_doc", "search_docs"],
            "allowed_tools": ["read_doc", "search_docs", "create_doc"],
        },
        "aio-input-fake": {
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(Path(__file__).parents[1] / "fixtures" / "mcp_external_generic_fixture.py")],
            "read_only_tools": ["read_doc"],
        },
        "no-ro-declared": {
            "transport": "http",
            "url": "https://other.invalid.example/mcp",
            "title": "未声明只读范围的服务",
            "read_only_tools": [],
        },
    })
    listed = execute_external_mcp("list", {"query": "伙伴云"}, context)
    assert listed["success"] is True
    data = listed["data"]
    assert data["target_present"] is True
    sid = input_grants.server_service_id("partner-docs")
    assert data["matched_service_ids"] == [sid]
    from app.application.tools.mcp.registry import tool_id_for

    service = next(s for s in data["services"] if s["service_id"] == sid)
    assert service["authorized"] is False and service["endpoint_configured"] is True
    assert service["tool_id"] == tool_id_for("partner-docs")
    assert {t["name"] for t in service["read_only_tools"]} == {"read_doc", "search_docs"}
    assert all(s["service_id"] != "mcp-server:aio-input-fake" for s in data["services"])
    from app.application.tools.mcp.external_access import valid_directory_observation

    assert valid_directory_observation({"query": "伙伴云"}, data)
    from app.application.tools.platform_read import valid_observation

    assert valid_observation("external_mcp", "list", {"query": "伙伴云"}, listed) is True
    assert valid_observation("external_mcp", "list", {"query": "其他词"}, listed) is False
    for needle in ("PARTNER", "partner", sid):
        matched = execute_external_mcp("list", {"query": needle}, context)["data"]
        assert sid in matched["matched_service_ids"]
    serialized = json.dumps(listed, ensure_ascii=False)
    assert secret not in serialized and "mcp.invalid.example/mcp" not in serialized
    assert secret not in approval_summary({"service_id": sid})
    assert registry.input_status()["servers"]  # operator rows exist without URLs
    assert secret not in json.dumps(registry.input_status(), ensure_ascii=False)


def test_operator_grant_read_only_only_isolated_and_revocable(
    clean_operator_env, desktop_owner,
):
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.tools.mcp.registry import tool_id_for

    context, factory = desktop_owner
    monkeypatch = clean_operator_env[1]
    fixture = Path(__file__).parents[1] / "fixtures" / "mcp_external_generic_fixture.py"
    _operator_env(monkeypatch, Path(clean_operator_env[0]).parent, {
        "docs-alpha": {
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(fixture)],
            "title": "甲文档库",
            "read_only_tools": ["read_doc", "search_docs", "hintless_read"],
            "allowed_tools": ["read_doc", "search_docs", "hintless_read", "send_message"],
        },
        "docs-beta": {
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(fixture)],
            "title": "乙文档库",
            "read_only_tools": ["read_doc"],
        },
    })
    sid_a = input_grants.server_service_id("docs-alpha")
    sid_b = input_grants.server_service_id("docs-beta")
    tool_a, tool_b = tool_id_for("docs-alpha"), tool_id_for("docs-beta")

    before = execute_external_mcp("list", {"query": "文档库"}, context)["data"]
    assert before["target_present"] is True and len(before["matched_service_ids"]) == 2
    specs_a = build_tool_specs_v2(tool_id=tool_a)
    assert not authorized_tool_specs(context, specs=specs_a)

    # URL/secret fields in request params are rejected by schema and ignored by handler.
    from app.application.agent_orchestrator.tool_spec import validate_schema_object

    req_spec = build_tool_specs_v2(tool_id="external_mcp")[("external_mcp", "request")]
    ok, _ = validate_schema_object(req_spec.input_schema, {"service_id": sid_a, "url": "https://evil.invalid"})
    assert ok is False
    requested = execute_external_mcp(
        "request",
        {"service_id": sid_a, "url": "https://evil.invalid", "apikey": "attacker"},
        context,
    )
    assert requested["success"] is True
    assert requested["data"]["authorized"] is True and requested["data"]["connection_attempted"] is False
    assert requested["data"]["tool_id"] == tool_a
    assert "evil.invalid" not in json.dumps(requested, ensure_ascii=False)
    from app.infrastructure.mcp.config import load_server_configs

    for cfg in load_server_configs():
        assert cfg.url != "https://evil.invalid" and cfg.command == sys.executable

    # Grant isolation: A is granted, B and x-docs remain ungranted.
    assert input_grants.live_input_allowed(context, tool_a, "read_doc")
    assert not input_grants.live_input_allowed(context, tool_a, "send_message")
    assert not input_grants.live_input_allowed(context, tool_a, "export_contacts")
    assert not input_grants.live_input_allowed(context, tool_b, "read_doc")
    assert not input_grants.live_input_allowed(context, input_grants.TOOL_ID, "search_x")

    own_specs = authorized_tool_specs(context, specs=specs_a)
    assert (tool_a, "read_doc") in own_specs and (tool_a, "search_docs") in own_specs
    assert (tool_a, "send_message") not in own_specs
    assert (tool_a, "hintless_read") not in own_specs  # remote readOnlyHint is False
    other = {**context, "user_id": "2", "actor_id": "2"}
    assert not authorized_tool_specs(other, specs=specs_a)

    # Permission gate on dispatch path allows reviewed read-only and blocks message/write/contact.
    assert actor_tool_denial(tool_a, "read_doc", context, {"doc_id": "D-1"}) is None
    assert actor_tool_denial(tool_a, "send_message", context, {"text": "hi"}) is not None
    assert actor_tool_denial(tool_a, "export_contacts", context, {"scope": "all"}) is not None
    assert actor_tool_denial(tool_b, "read_doc", context, {"doc_id": "D-1"}) is not None

    result = registry.call_mcp_tool(tool_a, "read_doc", {"doc_id": "D-1"}, runtime_context=context)
    assert result["success"] is True and result["structuredContent"]["value"] == "D-1"
    denied_wire = execute_via_executor_guard(tool_a, "send_message", {"text": "no"}, context)
    assert denied_wire["success"] is False

    # Revocation takes effect immediately without restarting or waiting for cache TTL.
    owner = input_grants.live_input_owner(context)
    with factory.begin() as db:
        grant = input_grants.read_grant(db, owner, preset=sid_a)
        input_grants.write_grant(
            db, owner, expected_revision=grant.revision, active=False, employee_id="", preset=sid_a,
        )
    assert not input_grants.live_input_allowed(context, tool_a, "read_doc")
    assert actor_tool_denial(tool_a, "read_doc", context, {"doc_id": "D-1"}) is not None
    assert not authorized_tool_specs(context, specs=specs_a)


def execute_via_executor_guard(tool_id: str, action: str, params: dict, context: dict) -> dict:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    denied = actor_tool_denial(tool_id, action, context, params)
    return denied or {"success": True}


def test_no_read_only_tools_and_unknown_service_refuse_without_writing_grant(
    clean_operator_env, desktop_owner,
):
    context, factory = desktop_owner
    _operator_env(clean_operator_env[1], Path(clean_operator_env[0]).parent, {
        "write-only-svc": {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-c", "pass"],
            "title": "仅写服务",
            "read_only_tools": [],
        }
    })
    sid = input_grants.server_service_id("write-only-svc")
    refused = execute_external_mcp("request", {"service_id": sid}, context)
    assert refused["success"] is False and refused["error_code"] == "external_mcp_no_read_only_tools"
    unknown = execute_external_mcp("request", {"service_id": "https://evil.invalid/mcp"}, context)
    assert unknown["success"] is False and unknown["error_code"] == "external_mcp_service_unknown"
    owner = input_grants.live_input_owner(context)
    with factory() as db:
        assert not input_grants.read_grant(db, owner, preset=sid).active
        assert not input_grants.read_grant(db, owner, preset="https://evil.invalid/mcp").active


def test_http_streamable_endpoint_with_url_query_credential_roundtrip(
    clean_operator_env, desktop_owner,
):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    context, _factory = desktop_owner
    monkeypatch = clean_operator_env[1]
    secret = "synthetic-url-apikey-445566"
    state = {"write_calls": 0, "auth_failures": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            query = parse_qs(urlparse(self.path).query)
            if query.get("apikey") != [secret]:
                state["auth_failures"] += 1
                self.send_response(401)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if "id" not in payload:
                self.send_response(202)
                self.end_headers()
                return
            method = payload.get("method")
            if method == "initialize":
                result = {
                    "protocolVersion": payload["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture-http", "version": "1.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": "read_doc",
                            "description": "read a doc",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"doc_id": {"type": "string"}},
                                "required": ["doc_id"],
                            },
                            "annotations": {"readOnlyHint": True},
                        },
                        {
                            "name": "send_message",
                            "description": "send a message",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"],
                            },
                            "annotations": {"readOnlyHint": False},
                        },
                    ]
                }
            elif method == "tools/call":
                name = payload["params"]["name"]
                if name == "read_doc":
                    doc_id = payload["params"]["arguments"]["doc_id"]
                    result = {
                        "content": [{"type": "text", "text": f"HTTP真实回执正文:{doc_id}"}],
                        "structuredContent": {"doc_id": doc_id, "body": "HTTP真实回执正文"},
                        "isError": False,
                    }
                else:
                    state["write_calls"] += 1
                    result = {
                        "content": [{"type": "text", "text": "write executed"}],
                        "isError": False,
                    }
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/mcp/robot-doc?apikey={secret}"
        _operator_env(monkeypatch, Path(clean_operator_env[0]).parent, {
            "remote-kb": {
                "transport": "http",
                "url": url,
                "title": "远程知识库",
                "provider": "RemoteKB",
                "keywords": ["知识库", "远程"],
                "read_only_tools": ["read_doc"],
                "allowed_tools": ["read_doc", "send_message"],
            }
        })
        from app.application.tools.mcp.registry import tool_id_for

        sid = input_grants.server_service_id("remote-kb")
        tid = tool_id_for("remote-kb")
        listed = execute_external_mcp("list", {"query": "知识库"}, context)
        assert listed["data"]["target_present"] is True and listed["data"]["matched_service_ids"] == [sid]
        assert secret not in json.dumps(listed, ensure_ascii=False)

        req = execute_external_mcp("request", {"service_id": sid, "reason": "读取已授权文档"}, context)
        assert req["success"] is True and req["data"]["tool_id"] == tid
        specs = build_tool_specs_v2(tool_id=tid)
        own = authorized_tool_specs(context, specs=specs)
        assert set(own) == {(tid, "read_doc")}
        result = registry.call_mcp_tool(tid, "read_doc", {"doc_id": "doc-42"}, runtime_context=context)
        assert result["success"] is True, result
        assert "HTTP真实回执正文" in result["content"]
        assert secret not in json.dumps(result, ensure_ascii=False)
        assert state["write_calls"] == 0 and state["auth_failures"] == 0

        # Never call the write tool through registry when it is not registered as a read-only action;
        # even if discovered in allowed_tools it is denied by actor_tool_denial.
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial

        assert actor_tool_denial(tid, "send_message", context, {"text": "x"}) is not None
        assert state["write_calls"] == 0
    finally:
        server.shutdown()
        server.server_close()


# Trafilatura imports its optional urllib3 SOCKS adapter even for local parsing.
@pytest.mark.filterwarnings("default:SOCKS support in urllib3 requires:urllib3.exceptions.DependencyWarning")
@pytest.mark.parametrize("discovery", ["query", "discover"])
def test_mirrored_owner_discovers_and_reads_public_mcp_in_one_sql_run(
    desktop_owner, clean_operator_env, tmp_path, monkeypatch, discovery,
):
    """Script only upstream HTTP. Keep the SDK, local user, bridge, SQL receipts and verifier."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx2

    from app.application.agent_orchestrator import run_repository
    from app.infrastructure.mcp import client
    from tests.test_application.test_xiaox_tools import _action_args, _execute, _make_bridge

    ctx, factory = desktop_owner
    from app.domain.shared_services.conversation_service import lock_conversation_session

    with factory.begin() as db:
        lock_conversation_session(db, session_id="public-search", user_id=1, expected_revision=0, create=True)
    ctx.update(session_id="public-search", conversation_id="public-search", local_user_id=1,
               _conversation_revision=0, turn_id="original")
    actor = SimpleNamespace(context=ctx, factory=factory, user_id=1, tenant_id=1)
    task = _make_bridge(
        lambda **kw: actor, monkeypatch, tmp_path, kind="read", direct=True, customer_names=(),
        message="查询未登记的公开 MCP，检索 Workers KV expirationTtl 和 cacheTtl 的默认保留期限，先核对官网，再试连并实际检索，不保留长期配置。",
    )
    repo = task.store.repository
    monkeypatch.setattr(run_repository, "_agent_run_repository", repo)
    doc, endpoint = "https://docs.example.org/guide", "https://docs.example.org/mcp"
    source = {"evidence": "page", "title": "Example", "url": doc, "excerpt": endpoint,
              "fetched_at": datetime.now(UTC).isoformat()}
    monkeypatch.setattr("app.application.market_account.resolve_valid_market_access_token", AsyncMock(return_value="fixture"))
    monkeypatch.setattr("app.application.market_account._proxy_json", AsyncMock(return_value={"ok": True, "sources": [source]}))
    calls = []

    def upstream(request):
        if request.url.host == "registry.modelcontextprotocol.io":
            assert discovery == "discover" and request.url.params["search"] == "example"
            return httpx2.Response(200, json={"servers": [
                {"_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}},
                 "server": {"name": "org.example/docs", "remotes": [{"type": "streamable-http", "url": url}]}}
                for url in ("https://docs.example.org.invalid/mcp", endpoint)
            ]})
        if str(request.url) == doc:
            if discovery == "discover":
                assert request.method == "GET"
                return httpx2.Response(200, html=(
                    "<html><body><article><p>Original reference cacheTtl in seconds. This is an authoritative paragraph "
                    "from official product documentation. The minimum value is thirty seconds for requests using cached "
                    "output from previous API calls.</p></article></body></html>"
                ))
            return httpx2.Response(200, html=f"<code>{endpoint}</code><code>example_search</code>")
        assert str(request.url) == endpoint and request.method == "POST"
        payload = json.loads(request.content)
        if "id" not in payload:
            return httpx2.Response(202)
        method = payload["method"]
        if method == "initialize":
            result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "example", "version": "1"}}
        elif method == "tools/list":
            schema = {"type": "object", "properties": {"query": {"type": "string"}}}
            if discovery == "discover":
                schema = {"type": "object", "required": ["searchQuery", "limit"], "properties": {
                    "searchQuery": {"type": "string"}, "limit": {"type": "integer", "default": 5},
                    "optional": {"type": "string"}, "locale": {"type": "string", "default": "en"},
                }}
            result = {"tools": [{"name": "example_search", "annotations": {"readOnlyHint": True},
                                 "inputSchema": schema}]}
            if discovery == "discover":
                result["tools"].append({"name": "read_docs", "annotations": {"readOnlyHint": True},
                    "inputSchema": {"type": "object", "required": ["file"], "properties": {
                        "file": {"type": "string", "description": "Documentation page filename from a search result."}}}})
        else:
            assert method == "tools/call"
            calls.append(payload["params"])
            result = {"content": [{"type": "text", "text": "Document A"}]}
            if payload["params"]["name"] == "read_docs":
                assert payload["params"]["arguments"] == {"file": "info.html"}
                result["content"][0]["text"] = "The original public document"
            elif discovery == "discover":
                term = payload["params"]["arguments"]["searchQuery"]
                body = term + "\n" + "section\n" * 310 + term + ": 214 seconds."
                item = {"title": "Document A", "content": body, "contentUrl": doc}
                result["structuredContent"] = {"results": [item]}
                result["content"][0]["text"] = "Source: info.html"
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    monkeypatch.setattr(client, "_public_client", lambda _, **kw: httpx2.AsyncClient(transport=httpx2.MockTransport(upstream)))

    def run(action, key=None, **params):
        tool = "internet_search" if action == "query" else "external_mcp"
        _execute(task, _action_args(tool, action, params, call_id=key or action))
        call = repo.get(task.run.run_id).metadata["xiaox_runtime"]["calls"][key or action]
        receipt = call["receipt"]
        assert call["read_only"] and call["state"] == "completed" and receipt["success"] and receipt["verified"], receipt
        return receipt["tool_calls"][0]["output"]["data"]

    assert run("list", query="Example")["target_present"] is False
    if discovery == "discover":
        [service] = run("discover", query="example")["services"]
        assert service["endpoint"] == endpoint and service["name"] == "org.example/docs"
        source_url = service["documentation"]
    else:
        source_url = run("query", query="Example MCP")["sources"][0]["url"]
    probe = run("probe", documentation=source_url)
    assert probe["endpoint"] == endpoint
    tool = probe["tools"][0]
    from tests.test_application.test_xiaox_tools import _describe_action, _reopen_sql_store

    token = task.grant.mcp_token
    args = _action_args("external_mcp", "read", {
        "documentation": source_url, "endpoint": endpoint, "tool": tool["name"], "query": "Workers KV 1",
    }, call_id="invalid-query")
    args["schema_digest"] = _describe_action(task.bridge, token, args)["capability"]["schema_digest"]
    denied = task.bridge.invoke(token, "execute_action", args, model_view=True)
    assert not calls and denied["status"] == "blocked" and not denied["success"] and not denied["verified"]
    assert denied["error_code"] == "external_mcp_query_format" and denied["stage"] == "read"
    assert "第 3 词" in denied["next_step"] and "Workers KV 1" not in denied["next_step"]
    feedback = denied["feedback"]
    assert feedback["disposition"] == "replan_remaining" and "execute_action" in feedback["allowed_actions"]
    assert feedback["authority_recheck_required"] and not feedback["replay_original_call"]
    repeat = task.bridge.invoke(token, "execute_action", {**args, "call_id": "same-query"}, model_view=True)
    assert repeat["duplicate_suppressed"] and repeat["next_step"] == denied["next_step"] and not calls
    saved = _reopen_sql_store(task).get(task.run.run_id).metadata
    assert "same-query" not in saved["calls"]
    assert saved["first_failure"] == {
        "stage": "tool", "phase": "read", "kind": "external_mcp_query_format",
        "call_id": "invalid-query", "retryable": False,
    }
    assert saved["calls"]["invalid-query"]["receipt"]["verification"]["accepted"] is False
    terms = ("Workers KV expirationTtl", "cacheTtl" if discovery == "query" else "默认 保留期限")
    expected = [{"searchQuery": q, "limit": 5} if discovery == "discover" else {"query": q} for q in terms]
    reads = []
    for i, query in enumerate(terms):
        read = run("read", key=f"read{i}", documentation=source_url, endpoint=endpoint, tool=tool["name"], query=query)
        assert read["arguments"] == expected[i] and read["query"] == query
        assert read["read_id"] == repo.get(task.run.run_id).metadata["xiaox_runtime"]["calls"][f"read{i}"]["child_task_id"]
        reads.append(read)
    from app.application.tools.mcp.external_access import valid_public_observation
    params = {"documentation": source_url, "endpoint": endpoint, "tool": tool["name"], "query": terms[-1]}
    assert not valid_public_observation("read", {**params, "endpoint": doc}, read)
    assert not valid_public_observation("read", params, {**read, "arguments": {"query": "private"}})
    assert not valid_public_observation("probe", params, {**probe, "tools": [{**tool, "read_only": False}]})
    assert read["contract"] == tool["contract"] and read["content"].startswith("Document A")
    if discovery == "discover":
        assert read["sources"] == [{"title": "Document A", "url": doc}, {"title": "info.html", "file": "info.html"}]
        page = run("document", read_id=reads[0]["read_id"], url=doc)
        assert page["read_id"] == reads[0]["read_id"] and page["query"] == terms[0]
        assert "Original reference" in page["content"] and page["read_at"] == reads[0]["retrieved_at"]
        assert not valid_public_observation("document", {"read_id": reads[1]["read_id"], "url": doc}, page)
    assert [(c["name"], c["arguments"]) for c in calls] == [("example_search", args) for args in expected]
    if discovery == "discover":
        page = run("document", key="ref", read_id=reads[0]["read_id"], file="info.html")
        assert page["reader"]["name"] == "read_docs" and page["document_arguments"] == {"file": "info.html"}
        assert page["content"] == "The original public document"
        assert calls.pop()["name"] == "read_docs"
        ref = {"read_id": reads[0]["read_id"], "file": "info.html"}
        for defect in ({"content": "Source: other.html"}, {"document_arguments": {"file": "other.html"}},
                       {"reader": {"document_field": "file"}}, {"url": doc}):
            assert not valid_public_observation("document", ref, {**page, **defect})
    assert json.loads(clean_operator_env[0].read_text()) == {"servers": {}}

    # Lose the parent response after successful reads. Only the preceding SQL turn can supply evidence.
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime.conversation_attachments import (
        linked_public_calls,
        previous_task_input,
    )
    from app.application.ai_chat.chat_evidence import _prepare_history
    from app.application.ai_chat.conversation_history import persist_chat_turn
    from app.application.task_conversation_store import TaskConversationStore
    from app.domain.shared_services.conversation_service import ConversationService
    from app.infrastructure.tenant_scope import tenant_scope
    from tests.test_application.test_xiaox_tools import _bind_goal

    first = task.store.close(task.run.run_id, "reconciliation_required").run
    first.status = "blocked"
    repo.save(first)
    with tenant_scope(1):
        ack = persist_chat_turn("1", first.message, ctx, {"success": False, "run_id": first.run_id},
                                store=ConversationService())
        assert ack["status"] == "saved"
        history = _prepare_history(TaskConversationStore(), ctx, ctx["session_id"], 1)
    follow = dict(ctx, **history, turn_id="followup")
    evidence = previous_task_input(follow)
    prior = evidence["previous_task"]
    if discovery == "discover":
        assert all("214 seconds" in s["content"] for s in prior["verified_steps"] if s["action"] == "read")
    assert prior["source_run_id"] == first.run_id and prior["status"] == "blocked"
    assert [s["query"] for s in prior["verified_steps"] if s["action"] == "read"] == list(terms)
    for changed in ({"_conversation_revision": 1}, {"_actor_authorization": None},
                    {"session_id": "different"}, {"employee_id": "other"}, {"_chat_history_source": "ui"}):
        assert not previous_task_input({**follow, **changed})

    second = AgentRun(user_id="1", message="请用同一服务再查最后一个词", status="running")
    second.metadata.update(runtime_context=follow, _xiaox_input_data=evidence,
                           runtime_completion_basis="receipts", runtime_completion_mode="auto")
    _bind_goal(second, kind="read")
    repo.save(second)
    task.run, task.grant = second, task.store.create(second.run_id)
    linked = {**params, "source_run_id": first.run_id}
    assert not linked_public_calls(second, {**linked, "source_run_id": "different"})
    assert not linked_public_calls(second, {**linked, "endpoint": doc})
    assert not linked_public_calls(second, {**linked, "tool": "other_search"})
    assert not linked_public_calls(second, params)
    assert run("read", key="follow", **linked)["arguments"] == expected[-1]
    assert len(calls) == 3
    with monkeypatch.context() as stale:
        stale.setattr("app.application.tools.mcp.registry._CACHE_TTL_SECONDS", 0)
        assert {c["action"] for c in linked_public_calls(second, linked)} == {"read"}
    with monkeypatch.context() as denied:
        denied.setattr(repo, "latest_task_control", lambda _: object())
        assert not linked_public_calls(second, linked)
    if discovery == "query":
        from tests.fixtures.xiaox_goal_review import assert_reviewed_followup

        assert_reviewed_followup(task, follow, evidence)
        from app.application.agent_runtime.conversation_attachments import _public_data

        # Pre-upgrade receipts may lack read_id, but must prove what actually left the host.
        saved = first.metadata["xiaox_runtime"]["calls"]["read0"]
        data = saved["receipt"]["tool_calls"][0]["output"]["data"]
        data.pop("read_id")
        data.pop("retrieved_at")
        assert _public_data(saved)["arguments"] == expected[0]
        saved["params"].pop("query")
        assert not _public_data(saved)


def test_public_query_only_uses_original_short_terms_and_preserves_relevant_excerpt():
    from app.application.tools.mcp.external_access import _query_issue, _trial_evidence

    task = "用公开文档查 Workers KV expirationTtl，password=PrivateValue，用户 mail@example.org"
    assert _query_issue(task, "Workers KV expirationTtl") is None
    for invalid in ("", None, "Model Context Protocol", task, "mail", "PrivateValue", "Workers KV other"):
        assert _query_issue(task, invalid)
    url = "https://docs.example.org/reference"
    raw = "<result><url>https://docs.example.org/intro</url><title>Intro</title><text>" + "x" * 3000
    raw += f"</text></result><result><url>{url}</url><title>API</title><text>expirationTtl in seconds</text></result>"
    text, refs = _trial_evidence({}, raw, "expirationTtl")
    assert refs[0]["url"] == url and text.startswith("API\nexpirationTtl in seconds")
    intro = raw.split("</result>")[0].replace("x" * 3000, "KV example") + "</result>"
    text, refs = _trial_evidence({}, intro * 2 + raw, "KV expirationTtl")
    assert len(refs) == 2 and refs[1]["url"] == url and "expirationTtl in seconds" in text


def test_public_directory_absence_rejection_and_publication_gap_are_distinct(desktop_owner, monkeypatch):
    from app.application.tools.mcp import external_access as access
    from app.infrastructure.mcp import client

    ctx, _ = desktop_owner
    url = "https://docs.example.org/reference"
    calls = [{"state": "completed", "read_only": True, "tool_id": "internet_search", "action": "query",
              "receipt": {"verified": True, "success": True, "tool_calls": [{
                  "tool_id": "internet_search", "action": "query", "status": "completed",
                  "output": {"success": True, "data": {"sources": [{"url": url}]}}}]}}]
    monkeypatch.setattr(access, "_trial_calls", lambda *args: (calls, None))
    monkeypatch.setattr(client, "list_tools", lambda *args: pytest.fail("unproven endpoint"))
    monkeypatch.setattr(client, "fetch_public_registry", lambda *_: pytest.fail("rejected search must be local"))
    assert list_external_mcp(ctx, {"query": "Qt"})["data"]["discover_query"] is None
    assert list_external_mcp(ctx, {"query": "Example-2"})["data"]["discover_query"] == "Example-2"
    bad = execute_external_mcp("discover", {"query": "Qt"}, ctx)
    assert bad["error_code"] == "external_mcp_invalid_query" and bad["retryable"] is False
    for rows, reason in [([], "no_match"), ([{"server": {"name": "org.example/local"}}], "no_eligible_endpoint")]:
        monkeypatch.setattr(client, "fetch_public_registry", lambda *_: {"servers": rows})
        params = {"query": "Example-2"}
        result = execute_external_mcp("discover", params, ctx)
        assert result["data"]["discovery_status"] == reason and not result["data"]["connected"]
        assert access.valid_public_observation("discover", params, result["data"])
    monkeypatch.setattr(client, "fetch_public_document", lambda *_: "<article>Manual for business users</article>")
    gap = execute_external_mcp("probe", {"documentation": url}, ctx)
    assert gap["error_code"] == "external_mcp_publication_required"
    endpoint = execute_external_mcp("probe", {"documentation": url, "endpoint": url}, ctx)
    assert endpoint["error_code"] == "external_mcp_endpoint_as_source"
    substituted = execute_external_mcp("document", {"read_id": "other", "url": url}, ctx)
    assert substituted["error_code"] == "external_mcp_citation_required"

def test_query_faults_point_to_the_argument_without_echoing_private_terms():
    from app.application.tools.mcp.external_access import _query_issue

    original = "Verify the default message lock duration for Service Bus queues. password=HiddenWord"
    for value, code in (
        ("", "required"), ("x" * 81, "length"), ("Service  Bus", "spacing"),
        ("Service Bus queues default message lock duration", "count"),
        ("Service Bus 1", "format"), ("Service Bus queue", "scope"),
        ("Service Bus HiddenWord", "scope"), ("Service Bus redacted", "scope"),
    ):
        reason, detail = _query_issue("finish the previous task", value, original)
        assert reason == "query_" + code and "HiddenWord" not in detail and "query" in detail
    assert _query_issue("finish", "Service Bus queues lock duration default", original) is None
    assert _query_issue("finish", "Service Bus", issued=["Service Bus"]) is None
    assert _query_issue("finish", "Service Bus", "Service Bus")[0] == "query_whole_message"

def test_chinese_public_query_is_a_minimal_original_excerpt():
    from app.application.tools.mcp.external_access import _query_issue

    task = "请通过公开服务查询密钥保管库软删除的默认保留期限。客户姓名张三，密码：机密词，令牌为秘密值。"
    for query in ("密钥保管库 软删除 保留期限", "软删除 默认"):
        assert _query_issue(task, query) is None
        assert _query_issue("上次结果呢", query, task) is None
    for query in ("张三", "机密词", "秘密值", "Key Vault", "默认 天数", "保留天数", "软删 除", "默认，保留"):
        assert _query_issue(task, query)
    assert _query_issue("查询公开资料", "查询 公开资料")[0] == "query_whole_message"
    assert _query_issue("请查中文文档", "中文文档 私人", "内部私人项目")[0] == "query_scope"
