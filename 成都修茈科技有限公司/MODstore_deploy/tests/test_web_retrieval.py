"""Provider-independent quality, freshness and ownership contracts."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from modstore_server import research_tools as rt
from modstore_server.web_page_fetch import html_to_plain_text
from modstore_server.web_retrieval import evidence, project, ranked, variants


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    evidence.cache_clear()
    monkeypatch.setattr(rt, "_today_allowed", lambda key: (True, 1))
    monkeypatch.setenv("MODSTORE_SEARXNG_URL", "http://search.test")
    monkeypatch.setenv("MODSTORE_WEB_FETCH_PAGES", "0")
    monkeypatch.setattr("modstore_server.web_page_fetch.web_fetch_pages_enabled", lambda: False)
    yield
    evidence.cache_clear()


Q = "Python pathlib Path.glob site:docs.python.org"
ROW = {
    "title": "Python pathlib Path.glob",
    "content": "Path.glob returns matches",
    "url": "https://docs.python.org/3/library/pathlib.html",
    "engine": "docs",
    "publishedDate": "2025-01-01",
}


@pytest.mark.asyncio
async def test_parallel_rewrites_and_scoped_coalescing(monkeypatch):
    started = []
    ready = asyncio.Event()
    requests = variants(Q)
    assert len(requests) > 1 and all("site:docs.python.org" in q for q in requests)

    async def provider(q, max_results):
        started.append(q)
        if len(started) == len(requests):
            ready.set()
        await asyncio.wait_for(ready.wait(), 1)
        return [ROW, ROW, {**ROW, "url": "https://docs.python.org.other.example/fake"}]

    monkeypatch.setattr(rt, "searxng_search", provider)

    async def get(uid=7):
        return await rt.fetch_web_search_context_pack(query=Q, user_id=uid)

    a, b = await asyncio.gather(get(), get())
    assert a == b and a["ok"] and len(started) == len(requests)
    assert len(a["sources"]) == 1 and a["sources"][0]["engine"] == "docs"
    assert a["sources"][0]["published"] == "2025-01-01"
    assert ROW["url"] in a["context_pack"] and a["sources"][0]["excerpt"] in a["context_pack"]
    await get()
    assert len(started) == len(requests)
    await get(9)
    assert len(started) == 2 * len(requests)
    monkeypatch.setattr(rt, "_today_allowed", lambda key: (False, 2))
    assert (await get())["error"] == "rate_limited"


@pytest.mark.asyncio
async def test_zero_results_are_not_success_or_cached(monkeypatch):
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(rt, "searxng_search", search)
    free = AsyncMock()
    monkeypatch.setattr(rt, "_web_search_free_tier", free)
    first = await rt.fetch_web_search_context_pack(query=Q, user_id=7)
    assert not first["ok"] and not first["sources"] and not first["context_pack"]
    search.return_value = [ROW]
    assert (await rt.fetch_web_search_context_pack(query=Q, user_id=7))["ok"]
    agent = await rt.internet_search_tool(Q)
    assert agent["sources"][0]["url"] == ROW["url"] and agent["text"] == agent["context_pack"]
    free.assert_not_awaited()


def test_deep_body_and_citations_match_the_budget():
    body = (
        "<nav>wrong menu</nav><article>"
        + "<p>Different paragraph of background information.</p>" * 200
    )
    body += "<p>Path.glob returns matches for a path pattern in Python pathlib.</p></article>"
    excerpt = html_to_plain_text(body, max_chars=560, query=Q)
    assert "Path.glob" in excerpt and "wrong menu" not in excerpt
    rows = ranked(
        Q, [{**ROW, "url": "https://docs.python.org", "title": "Python", "content": ""}, ROW], 5
    )
    assert rows[0]["url"] == ROW["url"]
    row = {**ROW, "page_content": "abcdef" * 350}
    pack = project([row, row], "docs", "now", 500)
    assert len(pack["context_pack"]) <= 500 and len(pack["sources"]) == 1


@pytest.mark.asyncio
async def test_timeout_in_one_variant_does_not_discard_another(monkeypatch):
    async def provider(q, max_results):
        if q == Q:
            raise TimeoutError
        return [ROW]

    monkeypatch.setattr(rt, "searxng_search", provider)
    assert (await rt.fetch_web_search_context_pack(query=Q, user_id=8))["ok"]


@pytest.mark.asyncio
async def test_scoped_site_index_and_single_failed_provider(monkeypatch):
    from modstore_server import web_page_fetch as fetch
    from modstore_server.web_retrieval import retrieve

    seed = {"url": "https://docs.python.org/index", "title": "Python", "content": "Home"}
    monkeypatch.setattr(rt, "searxng_search", AsyncMock(return_value=[seed]))
    monkeypatch.setattr(fetch, "web_fetch_pages_enabled", lambda: True)

    async def read(url, *, local_links, **kw):
        assert url == seed["url"]
        html = '<a href="/library/pathlib.html">Python pathlib Path.glob</a><a href="//elsewhere.test/other">Python pathlib Path.glob</a>'
        return html_to_plain_text(html, max_chars=500, local_links=local_links), None

    monkeypatch.setattr(fetch, "fetch_page_text", read)
    rows, engine, _ = await retrieve(Q, 4)
    assert engine == "searxng"
    assert [row["url"] for row in rows] == ["https://docs.python.org/library/pathlib.html"]


@pytest.mark.asyncio
async def test_overview_cannot_substitute_for_named_method(monkeypatch):
    result = {**ROW, "title": "Python pathlib", "content": "Python pathlib tutorial"}
    monkeypatch.setattr(rt, "searxng_search", AsyncMock(return_value=[result]))
    assert not (await rt.fetch_web_search_context_pack(query=Q, user_id=7))["ok"]
