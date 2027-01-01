"""Directory changes on the existing negotiated MCP connection cannot transfer authority."""

import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from app.infrastructure.mcp import client
from app.infrastructure.mcp.config import McpServerConfig


@pytest.mark.asyncio
async def test_anonymous_probe_pins_ip_and_preserves_tls_identity(monkeypatch):
    import httpx2

    from app.infrastructure.document_parsing import web_fetch

    url = "https://docs.vendor.com/mcp"
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setattr(web_fetch, "MAX_BYTES", 3)
    calls = []

    def resolve(host, *_a, **_k):
        calls.append(host)
        return [(2, 1, 6, "", ("93.184.216.34" if len(calls) == 1 else "127.0.0.1", 443))]

    async def send(self, request):
        assert request.url.host == "93.184.216.34" and request.url.path == "/mcp"
        assert request.headers["host"] == request.extensions["sni_hostname"] == "docs.vendor.com"
        assert not {"cookie", "authorization", "x-api-key"}.intersection(request.headers)
        if request.method == "GET":
            return httpx2.Response(307, headers={"Location": "/other"})
        return httpx2.Response(200, stream=httpx2.ByteStream(b"ok"))

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    async with client.public_http_client(url) as http:
        hidden = {"Cookie": "secret", "Authorization": "secret", "X-API-Key": "secret"}
        assert (await http.post(url, headers=hidden)).text == "ok"
        with pytest.raises(client.McpClientError, match="限制"):
            await http.post(url)
        with pytest.raises(client.McpClientError, match="跳转"):
            await http.get(url)
        with pytest.raises(client.McpClientError, match="地址范围"):
            await http.get("https://other.vendor.com/mcp")
    assert calls == ["docs.vendor.com"]


def test_public_probe_cannot_use_private_kb_override_or_mixed_answers(monkeypatch):
    from app.infrastructure.document_parsing import web_fetch

    for target in ["http://docs.vendor.com", "https://a@docs.vendor.com", "https://docs.vendor.com?k=v",
                   "https://docs.vendor.com:8443", "https://docs.vendor.com/#anchor", "https://127.0.0.1/"]:
        with pytest.raises(ValueError):
            client.public_http_client(target)
    monkeypatch.setenv("XCAGI_KB_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.setattr(web_fetch, "_public_dns_addresses", lambda host: pytest.fail(host))
    for addrs in [["127.0.0.1"], ["198.18.0.7", "192.168.1.1"], ["93.184.216.34", "198.19.3.1"]]:
        infos = [(2, 1, 6, "", (ip, 443)) for ip in addrs]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, items=infos, **kw: items)
        with pytest.raises(ValueError, match="内网"):
            web_fetch.assert_public_http_url("https://docs.vendor.com", public_probe=True)


def test_public_probe_revalidates_synthetic_dns_and_limits_wire_query(monkeypatch):
    import dns.message
    import dns.rrset
    import httpx2

    from app.infrastructure.document_parsing import web_fetch

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("198.18.0.8", 443))])
    replies = iter(["93.184.216.34", "10.0.0.1"])

    def resolve(self, request):
        assert str(request.url) == "https://8.8.8.8/dns-query"
        assert request.headers["host"] == request.extensions["sni_hostname"] == "dns.google"
        query = dns.message.from_wire(request.read())
        assert str(query.question[0]) == "docs.vendor.com. IN A"
        response = dns.message.make_response(query)
        response.answer.append(dns.rrset.from_text("docs.vendor.com.", 60, "IN", "A", next(replies)))
        return httpx2.Response(200, stream=httpx2.ByteStream(response.to_wire()))

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", resolve)
    for host in ("internal", "private.local", "gateway.lan"):
        with pytest.raises(ValueError):
            web_fetch.assert_public_http_url(f"https://{host}", public_probe=True)
    url = "https://docs.vendor.com/path"
    assert web_fetch.assert_public_http_url(url, public_probe=True) == "93.184.216.34"
    with pytest.raises(ValueError, match="内网"):
        web_fetch.assert_public_http_url(url, public_probe=True)


def test_public_probe_only_explicit_non_destructive_tools_and_safe_failures(monkeypatch):
    from dataclasses import replace

    config = McpServerConfig("public", transport="http", url="https://docs.vendor.com/mcp", public_probe=True)
    for change in ({"session_mode": "persistent"}, {"headers": {"x": "x"}}, {"auth": {"secret": "x"}},
                   {"transport": "stdio"}, {"command": "helper"}):
        with pytest.raises(ValueError):
            replace(config, **change)
    tools = [SimpleNamespace(name=name, annotations=SimpleNamespace(**annotations)) for name, annotations in [
        ("read", {"readOnlyHint": True}), ("unknown", {}), ("write", {"read_only_hint": False}),
        ("unsafe", {"read_only_hint": True, "destructive_hint": True}),
    ]]
    monkeypatch.setattr(client, "_sync", lambda *_: (tools, ()))
    assert [info.name for info in client.list_tools(config)] == ["read"]
    assert client.call_tool(config, "read", {})["error_code"] == "mcp_catalog_required"

    def fail(*args):
        raise OSError("arbitrary private detail")

    monkeypatch.setattr(client, "_sync", fail)
    with pytest.raises(client.McpClientError, match="连接") as error:
        client.list_tools(config)
    assert "private" not in str(error.value)


def test_public_document_only_returns_complete_text(monkeypatch):
    import httpx2

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 443))])
    types = iter(["text/html; charset=utf-8", "application/octet-stream"])

    async def send(self, request):
        return httpx2.Response(200, headers={"Content-Type": next(types)}, stream=httpx2.ByteStream(b"manual"))

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    url = "https://docs.vendor.com/overview"
    assert client.fetch_public_document(url) == "manual"
    with pytest.raises(client.McpClientError, match="HTML"):
        client.fetch_public_document(url)


def test_registry_only_gets_public_provider_and_never_lifts_probe_constraints(monkeypatch):
    import httpx2

    url = "https://registry.modelcontextprotocol.io/v0.1/servers?search=microsoft&version=latest&limit=100"
    for invalid in ("", "a", "microsoft learn", "a.b", "x&limit=1", "user@domain", "x" * 25, "©"):
        with pytest.raises(client.McpClientError):
            client.fetch_public_registry(invalid)
    with pytest.raises(ValueError):
        client.public_http_client(url)
    for invalid_url in (url + "&auth=123", url.replace("registry.", "other."), url.replace("100", "999")):
        with pytest.raises(client.McpClientError):
            client._public_client(invalid_url, registry=True)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 443))])
    replies = iter([b'{"servers":[],"metadata":{"count":0}}', b'{"servers":{}}', b" " * (1024 * 1024 + 1)])

    async def send(self, request):
        assert request.method == "GET" and request.url.copy_with(host=request.headers["host"]) == httpx2.URL(url)
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, stream=httpx2.ByteStream(next(replies)))

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    assert client.fetch_public_registry("Microsoft") == {"servers": [], "metadata": {"count": 0}}
    for error in ("清单", "限制"):
        with pytest.raises(client.McpClientError, match=error):
            client.fetch_public_registry("microsoft")


@pytest.mark.asyncio
async def test_public_session_rechecks_read_only_even_if_digest_matches():
    tool = SimpleNamespace(name="search", annotations=SimpleNamespace(readOnlyHint=True, destructiveHint=True))

    async def list_tools(**kwargs):
        return SimpleNamespace(tools=[tool], next_cursor=None)

    digest = client.contract_digest(client._tool_info(tool, public=True))
    session = SimpleNamespace(list_tools=list_tools)
    assert not await client._SessionCatalog(public=True).permits(session, "search", digest, lambda: True)


def test_public_catalog_connection_failure_is_not_contract_change(monkeypatch):
    async def unavailable(**kwargs):
        raise TimeoutError

    async def connect(config, run):
        return await run(SimpleNamespace(list_tools=unavailable))

    monkeypatch.setattr(client, "_with_session", connect)
    config = McpServerConfig("public", transport="http", url="https://docs.vendor.com/mcp", public_probe=True)
    result = client.call_tool(config, "search", {}, expected_contract="known", confirm_catalog_config=lambda: True)
    assert (result["error_code"], result["execution_status"]) == ("mcp_catalog_unavailable", "not_started")


SERVER = """
import asyncio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.stdio import stdio_server

app = MCPServer("changing-tools", log_level="ERROR")

@app.tool()
async def stable() -> str:
    return "stable"

@app.tool()
async def changing(number: int) -> str:
    return str(number)

@app.tool()
async def removed() -> str:
    return "original"

@app.tool()
async def update(ctx: Context) -> str:
    app.remove_tool("removed")
    app.remove_tool("changing")
    @app.tool(name="changing")
    async def replacement(text: str) -> str:
        return text
    @app.tool()
    async def added() -> str:
        return "new"
    for _ in range(5):
        await ctx.session.send_tool_list_changed()
    return "original update committed"

async def run():
    server = app._lowlevel_server
    async with stdio_server() as (rx, tx):
        options = server.create_initialization_options(NotificationOptions(tools_changed=True))
        await server.run(rx, tx, options)

import sys
if len(sys.argv) == 1:
    asyncio.run(run())
else:
    server = app._lowlevel_server
    get_capabilities = server.get_capabilities
    def negotiated_capabilities(notification_options=None, *args, **kwargs):
        return get_capabilities(NotificationOptions(tools_changed=True), *args, **kwargs)
    server.get_capabilities = negotiated_capabilities
    app.run(transport="streamable-http", host="127.0.0.1", port=int(sys.argv[1]))
"""


def test_real_negotiated_list_change_rereads_only_the_bound_session(tmp_path):
    script = tmp_path / "catalog.py"
    script.write_text(SERVER)
    config = McpServerConfig(
        name="catalog",
        command=sys.executable,
        args=(str(script),),
        session_mode="persistent",
        session_start_tools=("stable",),
        timeout_seconds=12,
    )
    try:

        def invoke(scope, name, args=None, **kw):
            return client.call_tool(config, name, args or {}, session_scope=scope, **kw)

        first = invoke("one", "stable")
        second = invoke("two", "stable")
        assert first["success"] and second["success"], (first, second)
        generation = first["session_id"]
        assert second["session_id"] != generation
        assert invoke("one", "update", expected_session_id=generation)["success"]
        for name, args in (("removed", {}), ("changing", {"number": 1}), ("added", {})):
            denied = invoke("one", name, args, expected_session_id=generation)
            assert (denied["error_code"], denied["outcome"], denied["session_id"]) == (
                "mcp_session_catalog_changed",
                "not_started",
                generation,
            )
        assert invoke("one", "stable", expected_session_id=generation)["success"]
        assert invoke("two", "changing", {"number": 5}, expected_session_id=second["session_id"])[
            "success"
        ]
        assert invoke("two", "removed", expected_session_id=second["session_id"])["success"]
    finally:
        client.close_all_sessions()


@pytest.mark.asyncio
async def test_invalidated_refresh_never_publishes_partial_results():
    catalog = client._SessionCatalog()
    signal = SimpleNamespace(method="notifications/tools/list_changed")
    tool = SimpleNamespace(name="current", inputSchema={"type": "object"}, annotations=None)
    reads = 0

    async def list_tools(**kwargs):
        nonlocal reads
        reads += 1
        if reads == 2:
            await catalog.notified(signal)
        return SimpleNamespace(tools=[tool], next_cursor="again" if reads == 3 else None)

    session = SimpleNamespace(list_tools=list_tools)
    assert await catalog.permits(session, "current", None)
    for _ in range(100):
        await catalog.notified(signal)
    assert not await catalog.permits(session, "current", None)
    assert not await catalog.permits(session, "current", None)  # duplicate name on page two
    assert await catalog.permits(session, "current", None)
    assert reads == 5
    await catalog.notified(signal)
    assert not await catalog.permits(session, "current", None, lambda: False)
    assert not await catalog.permits(
        session, "current", "not-the-authorized-contract", lambda: True
    )


def test_streamable_http_refresh_stays_on_original_generation(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen([sys.executable, str(script), str(port)])
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
        config = McpServerConfig(
            name="http-catalog",
            transport="http",
            url=f"http://127.0.0.1:{port}/mcp",
            session_mode="persistent",
            session_start_tools=("stable",),
            timeout_seconds=10,
        )
        first = client.call_tool(config, "stable", {}, session_scope="original")
        assert first["success"], first
        scope = {"session_scope": "original", "expected_session_id": first["session_id"]}
        assert client.call_tool(config, "update", {}, **scope)["success"]
        denied = client.call_tool(config, "removed", {}, **scope)
        assert denied["error_code"] == "mcp_session_catalog_changed", denied
        resumed = client.call_tool(config, "stable", {}, **scope)
        assert resumed["success"] and resumed["session_id"] == first["session_id"]
    finally:
        client.close_all_sessions()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@pytest.mark.parametrize(("status", "reason", "retryable"), [
    (422, "registry_rejected", False), (429, "registry_rate_limited", True),
    (503, "registry_unavailable", True), (403, "registry_refused", False),
])
def test_public_registry_preserves_cause_and_retryability(monkeypatch, status, reason, retryable):
    import httpx2

    def send(request):
        return httpx2.Response(status, text="do not forward arbitrary remote body")

    monkeypatch.setattr(client, "_public_client", lambda *a, **kw: httpx2.AsyncClient(transport=httpx2.MockTransport(send)))
    with pytest.raises(client.McpClientError) as error:
        client.fetch_public_registry("Example-2")
    assert (error.value.reason, error.value.retryable, error.value.status) == (reason, retryable, status)
    assert "remote body" not in str(error.value)


def test_public_search_shape_keeps_only_explicit_bounded_defaults_and_unambiguous_terms():
    from app.infrastructure.mcp.public import public_arguments, search_shape

    schema = {"type": "object", "required": ["q"], "properties": {
        "q": {"type": "string", "minLength": 12}, "language": {"type": "string", "default": "en"},
        "limit": {"type": "integer", "default": 7}, "key": {"type": "string", "default": "private"},
    }}
    tool = client.McpToolInfo("find_docs", "", schema, True)
    assert public_arguments(search_shape(tool), "Public terms") == {"q": "Public terms"}
    schema["required"].append("limit")
    assert public_arguments(search_shape(tool), "Public terms") == {"q": "Public terms", "limit": 7}
    schema["required"].append("key")
    assert search_shape(tool) is None
    schema["required"] = ["q", "language"]
    assert search_shape(tool) is None
    schema["required"] = []
    schema["properties"]["query"] = {"type": "string"}
    assert search_shape(tool) is None


def test_public_call_revalidates_real_query_on_same_session_before_dispatch(monkeypatch):
    tool = SimpleNamespace(name="search", annotations=SimpleNamespace(readOnlyHint=True),
                           inputSchema={"type": "object", "properties": {"query": {"type": "string", "minLength": 12}}})

    async def connect(config, run):
        async def tools(**kwargs):
            return SimpleNamespace(tools=[tool], next_cursor=None)

        return await run(SimpleNamespace(list_tools=tools, call_tool=lambda *a: pytest.fail("query contract mismatch")))

    monkeypatch.setattr(client, "_with_session", connect)
    config = McpServerConfig("public", transport="http", url="https://docs.vendor.com/mcp", public_probe=True)
    result = client.call_tool(config, "search", {"query": "short"}, confirm_catalog_config=lambda: True,
                              expected_contract=client.contract_digest(client._tool_info(tool, public=True)))
    assert result["error_code"] == "mcp_invalid_arguments" and result["execution_status"] == "not_started"


@pytest.mark.parametrize(("field", "accepted"), [("needle", True), ("access_token", False), ("url", False)])
def test_unambiguous_search_text_can_be_inferred_without_accepting_sensitive_or_address_fields(field, accepted):
    from app.infrastructure.mcp.public import search_shape

    schema = {"required": [field], "properties": {field: {"type": "string"}}}
    tool = client.McpToolInfo("find_docs", "", schema, True)
    assert (search_shape(tool) is not None) == accepted
    assert search_shape(client.McpToolInfo("process", "", schema, True)) is None
    schema["properties"][field]["description"] = "Public search terms"
    assert (search_shape(client.McpToolInfo("process", "", schema, True)) is not None) == accepted


def test_public_read_timeout_preserves_uncertainty_and_first_cause(monkeypatch):
    attempted = []

    def no_reply(*args, **kwargs):
        attempted.append(1)
        raise client.McpClientError("private detail", reason="timeout")

    monkeypatch.setattr(client, "_sync", no_reply)
    config = McpServerConfig("public", transport="http", url="https://docs.vendor.com/mcp", public_probe=True)
    out = client.call_tool(config, "search", {"query": "example"}, expected_contract="bound",
                           confirm_catalog_config=lambda: True)
    assert out["failure_reason"] == "timeout" and out["outcome"] == "unknown"
    assert out["reconciliation_required"] and not out["retryable"] and attempted == [1]
    assert "private detail" not in str(out)
