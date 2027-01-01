"""Public MCP transport, publication checks and bounded evidence projections."""

from __future__ import annotations

import asyncio
import re
import socket
import ssl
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

    from app.infrastructure.document_parsing.errors import DocumentSourceError

    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    if isinstance(exc, McpClientError) and exc.reason:
        return exc
    if isinstance(exc, DocumentSourceError):
        # The public resolver deliberately hides network details from its
        # caller. Only a temporary lookup error can justify re-resolving.
        cause = exc.__cause__
        temporary = (
            isinstance(cause, (httpx2.TimeoutException, httpx2.NetworkError, TimeoutError, ConnectionError))
            and not isinstance(cause.__cause__, ssl.SSLError)
            or isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_AGAIN
        )
        if temporary:
            return McpClientError("公共域名解析暂不可用，尚未连接目标；可在预算内重试原来源。",
                                  retryable=True, reason=f"{stage}_dns_unavailable")
        return McpClientError("地址未通过公共域名校验；请核实官方发布的公开来源。", reason=f"{stage}_address_unverified")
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


def _excerpt(text, terms, limit):
    """Keep short evidence intact. For long passages prefer a whole section or table row."""
    if len(text) <= limit:
        return text
    best, focus, offset = (0, 0, True), 0, 0
    for line in text.splitlines(keepends=True):
        folded = line.casefold()
        matches = [term for term in terms if term in folded]
        # At equal coverage prefer context over a heading repeating only the query.
        score = len(matches), sum(map(len, matches)), folded.strip(" #*\t\r\n") != " ".join(matches)
        if score > best:
            best, focus = score, offset + folded.find(max(matches, key=len))
        offset += len(line)
    start = min(max(0, focus - limit // 3), len(text) - limit)
    labels = []
    if start:
        start = max(start, text.find("\n", start, focus) + 1)
        # A value without its section and column labels is ambiguous.
        section = text.rfind("\n#", 0, start)
        if section >= 0 or text.startswith("#"):
            label = text[section + 1:start].split("\n", 1)[0]
            if len(label) < limit // 10:
                labels.append(label)
        if text.startswith("|", start):
            table = text.rfind("\n\n", 0, start)
            header = text[table + 2 if table >= 0 else 0:start].split("\n", 2)
            if (len(header) == 3 and header[0].startswith("|") and re.fullmatch(r"[| :\-]+", header[1])
                    and len(header[0]) + len(header[1]) < limit // 8):
                labels.extend(header[:2])
    heading = "\n".join(labels) + "\n…\n" if labels else ""
    if start and heading and start + limit >= len(text):
        start = len(text) - limit + len(heading)
        start = max(start, text.find("\n", start, focus) + 1)
    end = start + limit - len(heading)
    if end < len(text):
        edge = text.rfind("\n", max(focus, end - limit // 3), end)
        if edge > focus:
            end = edge
    return heading + text[start:end]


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
        # A provider's hit header owns its excerpt. Inline links inside the
        # excerpt (e.g. image credits) are not search results.
        rows = [{"title": hit[1], "url": hit[2], "text": hit[3]} for hit in re.finditer(
            r"^Title:[ \t]*([^\r\n]{1,512})\r?\nLink:[ \t]*(\S{1,1024})[ \t]*\r?\n"
            r"Page:[ \t]*[^\r\n]{1,1024}\r?\nContent:[ \t]*(.*?)(?=^Title:|\Z)",
            content[:100000], re.M | re.S,
        )]
    if not rows:
        rows = [{"title": label, "url": url, "text": content[max(0, start - 200):start + 700]}
                for match in re.finditer(r"\[([^\]\n]{1,180})\]\((https://[^\s()]{1,512})\)", content[:10000])
                for label, url, start in [(*match.groups(), match.start())]]
    terms = tuple(dict.fromkeys(query.casefold().split()))
    hits, matched = {}, set()
    for row in rows[:20]:
        url = (_result_url(row, "contentUrl") or _result_url(row, "url")).partition("#")[0]
        # A citation can authorize just a GET for its original page, never an MCP connection.
        if len(url) > 512 or not _valid_url(url) or not isinstance(row.get("title"), str) or not row["title"].strip():
            continue
        body = str(row.get("content") or row.get("text") or "").strip()
        folded = body.casefold()
        if any(term in folded for term in terms):
            matched.add(url)
        hits.setdefault((url, body), row["title"][:180])
    if hits:
        # Keep provider order even across languages. Distinct passages on the
        # same page share a citation, not a snippet.
        snippets, sources, remaining = [], {}, 6400
        for (url, body), title in hits.items():
            if matched and url not in matched:
                continue
            # Keep complete short hits, reserving space for the other passages.
            available = remaining - (3 - len(snippets)) * 1000
            if len(body) > min(3200, available):
                body = _excerpt(body, terms, min(1600, available))
            remaining -= len(body)
            sources.setdefault(url, {"title": title, "url": url})
            snippets.append(title + "\n" + body)
            if len(snippets) == 4:
                break
        return "\n".join(snippets), list(sources.values())
    return _excerpt(content.strip(), terms, 6000), []


def _field_id(name):
    return re.sub("[-_]", "", name).casefold() if isinstance(name, str) else ""


def _text_field(name):
    return (isinstance(name, str) and bool(re.fullmatch("[a-zA-Z][a-zA-Z0-9_-]{0,62}", name))
            and not re.search(r"uri|url|endpoint|host|path|auth|credential|token|secret|passw|key(?!word)|"
                              r"cookie|header|session|user|email|phone|account|tenant|identifier|id$|"
                              r"file|command|cmd|shell|script|executable|directory|folder|locator|symbol|"
                              r"filter|language|locale|version|module|product|intent|scope|namespace", _field_id(name)))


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
    if (schema.get("type", "object") != "object" or not isinstance(props, dict) or not isinstance(required, list)
            or not all(isinstance(k, str) and isinstance(props.get(k), dict) for k in required)):
        return None
    # An input's own role takes precedence over incidental mentions of a search
    # in a file reference, an instruction, or the description of a filter.
    fields = {}
    for key, prop in props.items():
        if (not _text_field(key) or not isinstance(prop, dict)
                or any(k in prop for k in ("format", "enum", "const", "contentEncoding"))
                or prop.get("writeOnly") or prop.get("readOnly")
                or prop.get("type") not in ("string", ["string", "null"], ["null", "string"])):
            continue
        label = str(prop.get("description", ""))[:240]
        if re.search(r"\b(?:file ?name|file path|shell|command|executable|url|uri|password|credential)s?\b|文件名|路径|命令", label, re.I):
            continue
        fields[key] = label
    candidates = [k for k in fields if k in required] or list(fields)
    named = [k for k in candidates if re.fullmatch(
        r"q|query|keywords?|terms?|search(?:query|keywords?|terms?|text)?", _field_id(k)
    )]
    if not named:
        named = [k for k in candidates if re.search(r"\b(?:search (?:terms?|text|query)|query string|keywords?)\b|检索词|搜索词|查询词", fields[k], re.I)]
    if not named and re.search(r"search|lookup|find|query|keyword|检索|搜索|查询", tool.name, re.I):
        named = [k for k in candidates if not fields[k] or _field_id(k) == "text"]
    if len(named) != 1:
        return None
    field = named[0]
    defaults = {k: props[k].get("default") for k in required if k != field}
    if not all(_safe_default(k, v) for k, v in defaults.items()):
        return None
    return {"query_field": field, "defaults": defaults}


def public_arguments(shape, query):
    if not isinstance(shape, dict) or "document_field" in shape:
        return None
    field, defaults = shape.get("query_field"), shape.get("defaults")
    if (not isinstance(query, str) or not query.strip() or not _text_field(field)
            or not isinstance(defaults, dict) or field in defaults
            or not all(_safe_default(k, v) for k, v in defaults.items())):
        return None
    return {field: query, **defaults}


_DOCUMENT_NAME = r"[a-zA-Z0-9][a-zA-Z0-9_-]*(?:[.][a-zA-Z0-9_-]+)*[.](?:html|md)"


def document_shape(tool):
    """Only a read-only, result-bound page reader, never a filesystem tool."""
    schema = tool.input_schema
    props = schema.get("properties")
    prop = props.get("file") if isinstance(props, dict) else None
    if (not tool.read_only or not re.fullmatch("[a-zA-Z0-9_.-]{1,100}", tool.name)
            or schema.get("type", "object") != "object" or schema.get("required") != ["file"]
            or not isinstance(prop, dict) or prop.get("type") != "string"
            or any(k in prop for k in ("format", "enum", "const", "contentEncoding", "writeOnly", "readOnly"))):
        return None
    label = str(prop.get("description", ""))[:512].casefold()
    role = f"{tool.name} {tool.description} {label}".casefold()
    if (not re.search(r"(?:^|[_.-])(?:read|fetch|get)(?:[_.-]|$)", tool.name, re.I)
            or not re.search(r"doc(?:umentation|ument|s)?(?: page)? file ?name|文档页?文件名", label)
            or not re.search(r"search (?:results?|hits?)|搜索结果|检索结果", label)
            or re.search(r"local|absolute|arbitrary|any (?:path|file)|file[ _-]?system|command|shell|本地|任意路径", role)):
        return None
    return {"document_field": "file"}


def document_arguments(shape, filename):
    if (not isinstance(shape, dict) or shape.get("document_field") != "file" or "query_field" in shape
            or not isinstance(filename, str) or len(filename) > 128 or not re.fullmatch(_DOCUMENT_NAME, filename)):
        return None
    return {"file": filename}


def document_references(content):
    """Project only a search result heading or a page's source line, never inline instructions."""
    if not isinstance(content, str):
        return []
    refs, fence = [], ""
    for i, line in enumerate(content[:10000].splitlines()):
        marker = line.lstrip()[:3]
        if marker in {"```", "~~~"}:
            fence = "" if fence == marker else fence or marker
            continue
        if fence or (i > 2 and not line.startswith("#")):
            continue
        match = re.fullmatch(
            rf"(?:#{{1,6}} +Result +[1-9][0-9]{{0,2}}:|Source:|\*\*Source:\*\*) +({_DOCUMENT_NAME})"
            r"(?: +\([a-zA-Z0-9_. -]{1,64}\))? *", line,
        )
        if match and len(match[1]) <= 128 and match[1] not in refs:
            refs.append(match[1])
    return refs[:10]


def document_text(page, url, query):
    from lxml import etree, html

    from app.infrastructure.document_parsing.web_fetch import extract_html_text

    page_title = ""
    if "<table" in page.casefold():
        # Isolated heading wrappers are often discarded as navigation by
        # article extractors. Keep their order with the tables they label.
        tree = html.fromstring(page)
        sections = tree.xpath("//main[.//table]") or tree.xpath("//article[.//table]")
        if len(sections) == 1:
            article = sections[0]
            for node in article.xpath(".//nav|.//script|.//style|.//svg|.//button|.//*[@hidden]|.//*[@aria-hidden='true']"):
                node.drop_tree()
            etree.strip_tags(article, "div", "section", "span")
            article.tag = "article"
            article.attrib.clear()
            page_title = (tree.findtext(".//head/title") or "").strip()
            root = html.fromstring("<html><body></body></html>")
            root.find("body").append(article)
            page = html.tostring(root, encoding="unicode")
    text, title = extract_html_text(page, url=url, markdown=True)
    return (page_title or title)[:180], _excerpt(text, query.casefold().split(), 7600), len(text) > 7600
