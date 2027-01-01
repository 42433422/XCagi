"""Public MCP transport, publication checks and bounded evidence projections."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit


class McpClientError(RuntimeError):
    """MCP 连接或调用失败；调用方按工具失败处理。"""

    def __init__(self, message: str, *, retryable: bool = False, reason: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.retryable, self.reason, self.status = retryable, reason, status


_REGISTRY = "https://registry.modelcontextprotocol.io/v0.1/servers"


REGISTRY_PREFIX = _REGISTRY + "/"
REGISTRY_TERM = r"[a-zA-Z][a-zA-Z0-9-]{1,22}[a-zA-Z0-9]"


def registry_query(value):
    return isinstance(value, str) and re.fullmatch(REGISTRY_TERM, value) is not None


def public_error(exc, stage):
    """Expose an actionable category without forwarding untrusted response bodies."""
    import httpx2

    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    if isinstance(exc, McpClientError) and exc.reason:
        return exc
    status = exc.response.status_code if isinstance(exc, httpx2.HTTPStatusError) else 0
    transient = status in {408, 425, 429} or status >= 500 or isinstance(exc, (OSError, httpx2.TransportError))
    if status == 429:
        reason, detail = "rate_limited", "服务限流，请等待恢复或换来源"
    elif transient or isinstance(exc.__cause__, OSError):
        transient = True
        reason, detail = "unavailable", "连接暂不可用，请换来源或在预算内等待恢复"
    elif status in {400, 422}:
        reason, detail = "rejected", "请求参数被拒绝，请按公开契约修正检索条件"
    elif status:
        reason, detail = "refused", "服务拒绝访问，请核对公开来源或换服务"
    else:
        reason, detail = "invalid_response", "连接或响应未通过校验，请核对来源和协议"
    return McpClientError(detail, retryable=transient, reason=f"{stage}_{reason}", status=status)


def _public_client(url: str, *, registry: bool = False):
    """Anonymous client pinned to the exact public URL, shared by docs and MCP."""
    import httpx2
    import idna

    from app.infrastructure.document_parsing.web_fetch import MAX_BYTES, assert_public_http_url

    parsed = urlsplit(url)
    if registry and not re.fullmatch(re.escape(_REGISTRY) + rf"\?search={REGISTRY_TERM}&version=latest&limit=100", url):
        raise McpClientError("只支持官方 MCP 目录的公开提供方检索")
    if (parsed.scheme != "https" or not parsed.hostname or parsed.port not in {443, None}
            or parsed.username is not None or ("?" in url and not registry) or "#" in url or "\\" in url
            or any(ord(ch) <= 32 for ch in url)):
        raise ValueError("仅允许无凭证、无查询参数的 HTTPS 443 公开地址")
    host = idna.encode(parsed.hostname, std3_rules=True).decode("ascii")
    endpoint = httpx2.URL(url)
    if endpoint.raw_host.decode("ascii") != host or "." not in host or not host.rpartition(".")[2].isalpha():
        raise ValueError("请输入有效的公共服务域名")

    class LimitedStream(httpx2.AsyncByteStream):
        def __init__(self, source):
            self.source = source

        async def __aiter__(self):
            nonlocal remaining
            async for chunk in self.source:
                remaining -= len(chunk)
                if remaining < 0:
                    raise McpClientError("公开服务返回内容超过读取限制")
                yield chunk

        async def aclose(self):
            await self.source.aclose()

    class PublicTransport(httpx2.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            nonlocal address
            if request.url != endpoint or request.method not in ({"GET"} if registry else {"GET", "POST", "DELETE"}):
                raise McpClientError("公开服务请求超出原始地址范围")
            if address is None:
                address = await asyncio.to_thread(assert_public_http_url, str(endpoint), public_probe=True)
            headers = {key: value for key, value in request.headers.items() if key in {
                "user-agent", "accept", "content-type", "content-length", "transfer-encoding",
                "mcp-session-id", "mcp-method", "mcp-name", "mcp-protocol-version", "last-event-id",
            }}
            headers.update({"Host": host, "Accept-Encoding": "identity"})
            pinned = httpx2.Request(
                request.method, endpoint.copy_with(host=address), headers=headers, stream=request.stream,
                extensions={"sni_hostname": host, "timeout": request.extensions.get("timeout", {})},
            )
            response = await super().handle_async_request(pinned)
            if response.is_redirect or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                await response.aclose()
                raise McpClientError("公开服务不接受跳转或压缩响应")
            response.stream = LimitedStream(response.stream)
            return response

    address, remaining = None, min(MAX_BYTES, 1024 * 1024) if registry else MAX_BYTES
    return httpx2.AsyncClient(
        transport=PublicTransport(trust_env=False), trust_env=False, follow_redirects=False, timeout=15.0,
    )


def _registry_endpoint(doc: str, endpoint: str) -> bool:
    # The registry verifies the namespace, not ownership of a remote URL.
    if not isinstance(doc, str) or not doc.startswith(REGISTRY_PREFIX) or not isinstance(endpoint, str):
        return False
    match = re.fullmatch(r"([a-z0-9-]+(?:[.][a-z0-9-]+)+)%2F[\w.-]+/versions/latest", doc[len(REGISTRY_PREFIX):])
    if not match or match[1].startswith("io.github."):
        return False
    domain = ".".join(reversed(match[1].split(".")))
    try:
        remote = urlsplit(endpoint)
        host = remote.hostname or ""
        return (len(endpoint) <= 256 and (host == domain or host.endswith("." + domain))
                and _valid_url(endpoint))
    except ValueError:
        return False


def _registry_services(rows):
    for row in rows:
        if not isinstance(row, dict):
            continue
        official = (row.get("_meta") or {}).get("io.modelcontextprotocol.registry/official") or {}
        server = row.get("server") or {}
        if official.get("status") != "active" or official.get("isLatest") is not True:
            continue
        name = str(server.get("name") or "")
        doc = REGISTRY_PREFIX + name.replace("/", "%2F") + "/versions/latest"
        for remote in server.get("remotes") or ():
            if not isinstance(remote, dict) or remote.get("type") != "streamable-http" or remote.get("headers"):
                continue
            endpoint = remote.get("url")
            if _registry_endpoint(doc, endpoint):
                yield {"name": name, "documentation": doc, "endpoint": endpoint}


def _valid_url(raw) -> bool:
    if not isinstance(raw, str):
        return False
    try:
        url = urlsplit(raw)
        return bool(
            url.scheme == "https" and url.hostname and url.netloc == url.hostname
            and not url.query and not url.fragment and re.fullmatch(r"/[a-zA-Z0-9_./~-]*", url.path)
            and ".." not in url.path and url.geturl() == raw
        )
    except ValueError:
        return False


def _same_origin(doc, endpoint) -> bool:
    return (doc != endpoint and _valid_url(doc) and _valid_url(endpoint)
            and urlsplit(doc).netloc == urlsplit(endpoint).netloc)


def _trial_evidence(result, content, query):
    """Preserve a complete, attributable item even when the SDK also emitted a long JSON text block."""
    from app.infrastructure.web_search.service import _result_url

    structured = result.get("structured_content") or result.get("structuredContent")
    rows = structured.get("results") if isinstance(structured, dict) else None
    if not isinstance(rows, list):
        # Some documentation servers emit a sequence of tagged text hits.
        rows = [dict(zip(("url", "title", "text"), match.groups(), strict=True))
                for block in content.split("<result>")[1:21]
                if (match := re.match(r"\s*<url>([^<]+)</url>\s*<title>([^<]+)</title>\s*<text>(.*?)</text>",
                                      block, re.S))]
    if not rows:
        rows = [{"title": label, "url": url, "text": content[max(0, start - 200):start + 700]}
                for match in re.finditer(r"\[([^\]\n]{1,180})\]\((https://[^\s()]{1,512})\)", content[:10000])
                for label, url, start in [(*match.groups(), match.start())]]
    terms = query.casefold().split()
    hits = []
    for row in rows[:20]:
        url = (_result_url(row, "contentUrl") or _result_url(row, "url")).partition("#")[0]
        # A citation can authorize just a GET for its original page, never an MCP connection.
        if len(url) > 512 or not _valid_url(url) or not isinstance(row.get("title"), str) or not row["title"].strip():
            continue
        source = {"title": row["title"][:180], "url": url}
        text = row.get("content") or row.get("text") or ""
        body = str(text)
        folded = body.casefold()
        matches = [term for term in terms if term in folded]
        score = sum(len(t) ** 2 * min(3, folded.count(t)) for t in matches)
        focus = folded.find(max(matches, key=len)) if matches else 0
        start = max(0, focus - 240)
        hits.append((score, source, body[start:start + 1050]))
    if hits:
        # Preserve the provider's first relevant hit alongside the densest distinct excerpt.
        first = next((hit for hit in hits if hit[0]), hits[0])
        others = [hit for hit in hits if hit[1]["url"] != first[1]["url"]]
        best = [first] + sorted(others, key=lambda hit: -hit[0])[:1]
        return "\n".join(s["title"] + "\n" + t for _, s, t in best), [s for _, s, _ in best]
    return content.strip()[:2400], []


def _field_id(name):
    return re.sub("[-_]", "", name).casefold() if isinstance(name, str) else ""


def _text_field(name):
    return (isinstance(name, str) and bool(re.fullmatch("[a-zA-Z][a-zA-Z0-9_-]{0,62}", name))
            and not re.search(r"uri|url|endpoint|host|path|auth|credential|token|secret|passw|key(?!word)|"
                              r"cookie|header|session|user|email|phone|account|tenant|identifier|id$", _field_id(name)))


def _safe_default(name, value):
    # Explicitly bound pagination defaults only. Never synthesize credentials, URLs or user input.
    return (_field_id(name) in {"limit", "count", "topk", "numresults", "maxresults", "pagesize", "page", "offset"}
            and type(value) is int and 0 <= value <= 100)


def search_shape(tool):
    """Omit optional properties, including those with defaults. Validate actual arguments on the live contract."""
    if not tool.read_only or not re.fullmatch("[a-zA-Z0-9_.-]{1,100}", tool.name):
        return None
    schema = tool.input_schema
    props, required = schema.get("properties"), schema.get("required", [])
    if (not isinstance(props, dict) or not isinstance(required, list)
            or not all(isinstance(k, str) and isinstance(props.get(k), dict) for k in required)):
        return None
    fields = [k for k, prop in props.items() if _text_field(k) and isinstance(prop, dict)
              and not prop.get("format") and not prop.get("writeOnly")
              and (prop.get("type") == "string" or prop.get("type") in (["string", "null"], ["null", "string"]))]
    candidates = [k for k in fields if k in required] or fields
    # A single text argument can be bound only with explicit search semantics.
    search = re.compile(r"search|lookup|find|query|keyword|检索|搜索|查询", re.I)
    explicit = [k for k in candidates if _field_id(k) == "q" or search.search(k)
                or search.search(str(props[k].get("description", ""))[:240])]
    if explicit:
        candidates = explicit
    elif not search.search(tool.name + " " + tool.description):
        return None
    if len(candidates) != 1:
        return None
    field = candidates[0]
    defaults = {k: props[k].get("default") for k in required if k != field}
    if not all(_safe_default(k, v) for k, v in defaults.items()):
        return None
    return {"query_field": field, "defaults": defaults}


def public_arguments(shape, query):
    field, defaults = shape.get("query_field"), shape.get("defaults")
    if not _text_field(field) or not isinstance(defaults, dict) or field in defaults or not all(
        _safe_default(k, v) for k, v in defaults.items()
    ):
        return None
    return {field: query, **defaults}


def document_text(page, url, query):
    from app.infrastructure.document_parsing.web_fetch import extract_html_text

    text, title = extract_html_text(page, url=url)
    folded = text.casefold()
    terms = sorted(query.casefold().split(), key=len, reverse=True)
    focus = next((folded.index(term) for term in terms if term in folded), 0)
    start = max(0, focus - 640)
    return title[:180], text[start:start + 3000], start > 0 or len(text) > 3000
