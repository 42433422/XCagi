"""Public search candidates, lexical ranking, and attributable passages."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

from async_lru import alru_cache

from .operational_errors import RECOVERABLE_ERRORS
from .web_page_fetch import is_fetchable_http_url

Row = dict[str, Any]
_SITE = re.compile(r"(?i)(?<!\S)site:(\S+)")
_WORD = re.compile(r"[a-zA-Z0-9_]+|[\u3400-\u9fff]+")


def variants(query: str) -> list[str]:
    """Keep originals, quoted phrases and site filters. Never add private context."""
    parts = _SITE.sub("", query).split()
    if len(parts) < 2 or '"' in query:
        return [query]
    # Rotate distinctive identifiers and quote long unsegmented phrases.
    suffix = " ".join(m.group() for m in _SITE.finditer(query))
    focus = next((x for x in parts if x.isascii() and x.isupper() and len(x) >= 2), parts[1])
    phrase = max(parts, key=len)
    alternatives = [query, " ".join([focus, *[x for x in parts if x != focus], suffix]).strip()]
    if any("." in part for part in parts) and focus.isascii():
        alternatives.append(f"{focus} {suffix}".strip())
    elif len(phrase) >= 5 and not phrase.isascii():
        alternatives.append(f'"{phrase}" {suffix}'.strip())
    else:
        if len(parts) > 3:
            alternatives.append(" ".join([parts[0], *parts[-2:], suffix]).strip())
    return list(dict.fromkeys(alternatives))


def terms(text: str) -> list[str]:
    words = []
    for part in _WORD.findall(text.casefold()):
        if part.isascii() or len(part) < 2:
            words.append(part)
        else:
            words.extend(part[i : i + 2] for i in range(len(part) - 1))
    return words


def ranked(query: str, candidates: list[Row], limit: int) -> list[Row]:
    domains = [host.lower().rstrip(".") for host in _SITE.findall(query)]
    tokens = set(terms(_SITE.sub("", query)))
    if not tokens:
        return []
    rows: dict[str, Row] = {}
    corpus = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        url = candidate.get("url")
        if not isinstance(url, str) or len(url) > 1500 or any(ch.isspace() for ch in url):
            continue
        try:
            clean = urldefrag(url)[0]
            host = (urlsplit(clean).hostname or "").lower().rstrip(".")
        except ValueError:
            continue
        if clean in rows or not is_fetchable_http_url(clean):
            continue
        if domains and not any(host == d or host.endswith("." + d) for d in domains):
            continue
        title = str(candidate.get("title") or "")[:220]
        snippet = str(candidate.get("content") or "")[:1500]
        doc = terms(
            title
            + " "
            + title
            + " "
            + snippet
            + " "
            + url
            + " "
            + str(candidate.get("page_content") or "")[:900]
        )
        # A broad brand hit by itself cannot support a multi-term query.
        if len(tokens) > 1 and len(tokens.intersection(doc)) < (3 if len(tokens) > 9 else 2):
            continue
        rows[clean] = dict(candidate, title=title or url, content=snippet, url=url)
        corpus.append(doc)
    if not rows:
        return []
    from .hybrid_retriever import _load_bm25s

    index = _load_bm25s().BM25(method="lucene")
    index.index(corpus, show_progress=False)
    scores = index.get_scores(sorted(tokens))

    # Prefer exact title/path hits over a tangential match in long boilerplate.
    def relevance(pair):
        score, row = pair
        key_terms = set(terms(row["title"] + " " + urlsplit(row["url"]).path))
        # A matching publisher and method identifier are strong signals for API references.
        publisher = tokens.intersection(terms(urlsplit(row["url"]).hostname or ""))
        passage = set(terms(str(row.get("page_content") or "")[:900]))
        identifiers = {
            name.split(".")[-1]
            for name in re.findall(r"\b\w+(?:\.\w+)+", _SITE.sub("", query.casefold()))
        }
        return (
            float(score)
            + 2 * len(tokens & key_terms)
            + 3 * len(publisher)
            + 5 * len(identifiers & passage)
        )

    return [
        row for _, row in sorted(zip(scores, rows.values()), key=relevance, reverse=True)[:limit]
    ]


async def _site_links(query: str, rows: list[Row], limit: int) -> list[Row]:
    """Follow at most one on-site index for an explicit site: constraint."""
    from .web_page_fetch import fetch_page_text, web_fetch_pages_enabled

    if not web_fetch_pages_enabled():
        return []
    for row in rows:
        url = row.get("url", "")
        if not isinstance(url, str) or not is_fetchable_http_url(url):
            continue
        if (urlsplit(url).hostname or "").lower() not in {h.lower() for h in _SITE.findall(query)}:
            continue
        links: list[dict[str, str]] = []
        await fetch_page_text(url, query=query, timeout=2.5, local_links=links)
        candidates = [
            {
                "url": urljoin(url, item["path"]),
                "title": item["title"],
                "crawl_engine": row["crawl_engine"],
            }
            for item in links
        ]
        return await asyncio.to_thread(ranked, query, candidates, min(3, limit))
    return []


async def retrieve(query: str, limit: int) -> tuple[list[Row], str, str | None]:
    from . import research_tools as rt

    async def collect(engine: str, q: str) -> list[Row]:
        try:
            async with asyncio.timeout(4):
                if engine == "bing":
                    rows, name, _ = await rt.web_search_crawl_parallel(q, max_results=limit)
                elif engine == "searxng":
                    rows, name = await rt.searxng_search(q, max_results=limit), engine
                elif engine == "tavily":
                    rows, name = await rt.tavily_search(q, max_results=limit), engine
                else:
                    rows, _, name = await rt._web_search_free_tier(q, limit)
                return [dict(row, crawl_engine=name) for row in rows if isinstance(row, dict)]
        except RECOVERABLE_ERRORS:
            return []

    primary = "searxng" if rt.searxng_instance_url() else "bing"
    batches = await asyncio.gather(*(collect(primary, q) for q in variants(query)))
    raw = [item for batch in batches for item in batch]
    selected = await asyncio.to_thread(ranked, query, raw, limit)
    if not selected and _SITE.search(query):
        selected = await _site_links(query, raw, limit)
    if not selected:
        # Only the configured aggregator decides which providers may receive a query.
        if primary == "searxng":
            return [], "", "聚合检索未返回匹配来源"
        backups = ["tavily", "free"] if rt.tavily_api_key() else ["free"]
        for engine in backups:
            other = await collect(engine, query)
            selected = await asyncio.to_thread(ranked, query, other, limit)
            if selected:
                break
    via = "+".join(dict.fromkeys(str(row["crawl_engine"]) for row in selected))
    return selected, via, None if selected else "没有匹配的公开来源或搜索服务未响应"


class NoEvidence(Exception):
    pass


async def uncached_evidence(scope: str, query: str, limit: int) -> tuple[list[Row], str, str]:
    from . import research_tools as rt

    rows, via, _ = await rt.web_search_with_fallback(query, max_results=limit)
    if not rows:
        raise NoEvidence
    enriched = await rt._web_results_for_llm(rows, max_results=limit, query=query)
    enriched = await asyncio.to_thread(ranked, query, enriched, limit)
    topic = _SITE.sub("", query)
    # For a named API, an overview that never mentions the requested member isn't evidence.
    identifiers = {
        name.casefold() for name in re.findall(r"\b[A-Z][a-zA-Z0-9_]+\.([a-z]\w*)\b", topic)
    }
    wanted = identifiers or set(terms(topic))
    enriched = [
        row
        for row in enriched
        if wanted.intersection(
            terms(str(row.get("page_content") or row.get("content") or "")[:1000])
        )
    ]
    if not enriched:
        raise NoEvidence
    return enriched, via, datetime.now(timezone.utc).isoformat(timespec="seconds")


evidence = alru_cache(maxsize=128, ttl=45)(uncached_evidence)


def project(rows: list[Row], via: str, at: str, cap: int) -> Row:
    """Only list URLs whose excerpts made it into the finite evidence budget."""
    blocks: list[str] = []
    sources: list[Row] = []
    for item in rows:
        passage = str(item.get("page_content") or item.get("content") or "").strip()
        if not passage:
            continue
        number = len(sources) + 1
        header = f"[{number}] {item['title']}\nURL: {item['url']}\n"
        remaining = cap - sum(map(len, blocks)) - len(header) - 2
        if remaining < 64:
            break
        excerpt = passage[: min(1400, remaining)]
        blocks.append(header + excerpt + "\n\n")
        sources.append(
            dict(
                id=number,
                title=item["title"],
                url=item["url"],
                kind="web",
                engine=item.get("engine") or item.get("crawl_engine") or via,
                published=str(item.get("publishedDate") or "")[:60],
                fetched_at=at,
                excerpt=excerpt,
                evidence="page" if item.get("page_content") else "snippet",
            )
        )
    if not sources:
        raise NoEvidence
    return dict(
        ok=True,
        via=via,
        context_pack="".join(blocks).strip(),
        sources=sources,
        warnings=[],
        web_error=None,
        error=None,
        pages_fetched=sum(s["evidence"] == "page" for s in sources),
    )
