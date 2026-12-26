"""Exercise real actor, catalog, dispatch and web receipt projection."""

from unittest.mock import AsyncMock, Mock

import pytest

from app.application.ai_chat.compat import direct_reply as lane
from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.application.capability_catalog import authorized_tool_specs
from app.application.tools.internet_search import answer_with_sources
from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

PAIR = ("internet_search", "query")
ROW = {
    "evidence": "page",
    "fetched_at": "2026-12-27T00:00:00+00:00",
    "title": "Python docs",
    "url": "https://docs.python.org/3/library/pathlib.html",
    "excerpt": "Path.read_text returns the decoded contents of the pointed-to file.",
}


@pytest.fixture
def upstream(monkeypatch):
    token = AsyncMock(return_value="fixture")
    proxy = AsyncMock(return_value={"ok": True, "sources": [ROW]})
    monkeypatch.setattr("app.application.market_account.resolve_valid_market_access_token", token)
    monkeypatch.setattr("app.application.market_account._proxy_json", proxy)
    return token, proxy


def test_search_employee_scope_and_original_session(trusted_actor, upstream):
    actor = trusted_actor(role="admin")
    token, proxy = upstream
    for grants, allowed in [([], False), (["internet_search.query"], True)]:
        context = dict(actor.context, employee_tool_allowlist=grants)
        assert (PAIR in authorized_tool_specs(context, include_aiopen=True)) == allowed
        result = execute_registered_workflow_tool(
            *PAIR, {"query": "Python pathlib", "_runtime_context": context}
        )
        assert result["success"] is allowed, result
    token.assert_awaited_once_with(actor.session_id, allow_latest=False)
    assert proxy.await_args.kwargs["json_body"]["query"] == "Python pathlib"
    assert result["data"]["sources"][0]["url"] == ROW["url"]


@pytest.mark.parametrize(
    "upstream_result",
    [
        {"ok": True, "sources": []},
        {"ok": False, "sources": [ROW]},
        {"ok": True, "sources": [{**ROW, "url": "javascript:void(0)"}]},
        {"ok": True, "sources": [{**ROW, "excerpt": ""}]},
        {"status_code": 429},
    ],
)
def test_empty_or_invalid_sources_fail(trusted_actor, upstream, upstream_result):
    upstream[1].return_value = upstream_result
    params = {"query": "Python pathlib", "_runtime_context": trusted_actor(role="admin").context}
    assert execute_registered_workflow_tool(*PAIR, params)["success"] is False


@pytest.mark.asyncio
async def test_search_selects_registered_tool_then_cites_evidence(
    trusted_actor, monkeypatch, upstream, local_tools
):
    actor = trusted_actor(role="admin")
    context = dict(actor.context, conversation_id="case")
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: False)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run", lambda p, **kw: p
    )
    responses = [
        '{"action":"internet_search","query":"pathlib read_text"}',
        '{"answer":"读取文件文本。","sources":[1]}',
    ]
    call = AsyncMock(side_effect=[{"choices": [{"message": {"content": v}}]} for v in responses])
    monkeypatch.setattr(lane.PersonaLlmClient, "chat_completion", call)
    progress = []
    result = await lane.direct_reply(
        Mock(),
        XcagiCompatChatBody(message="联网搜索 pathlib read_text", source="pro", mode="online"),
        context,
        on_read=progress.append,
    )
    assert result and ROW["url"] in result["response"], result
    assert "正在联网搜索" in progress
    assert upstream[1].await_args.kwargs["json_body"]["query"] == "pathlib read_text"
    assert result["data"]["search_run_id"]


@pytest.mark.asyncio
async def test_fabricated_citation_is_not_accepted():
    client = Mock(
        chat_completion=AsyncMock(
            return_value={"choices": [{"message": {"content": '{"answer":"test","sources":[2]}'}}]}
        )
    )
    result = await answer_with_sources({"result": {"data": {"sources": [ROW]}}}, "query", client)
    assert not result["success"]


def test_observation_must_match_original_request_and_site():
    from app.application.tools.platform_read import valid_observation

    q = "pathlib site:docs.python.org"
    data = {"sources": [{**ROW, "id": 1}], "query": q}
    output = {"success": True, "data": data}
    assert valid_observation(*PAIR, {"query": q}, output)
    assert not valid_observation(*PAIR, {"query": "something else"}, output)
    data["sources"][0]["url"] = "https://docs.python.org.other.example/a"
    assert not valid_observation(*PAIR, {"query": q}, output)
