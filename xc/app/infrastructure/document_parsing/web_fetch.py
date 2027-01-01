"""网页正文抓取（成熟组件复用：trafilatura，Apache-2.0）。

只用于知识库 URL 导入。默认拒绝内网/回环地址，逐跳校验重定向，
限制体积与跳数，避免 SSRF 与超大响应。
"""

from __future__ import annotations

import ipaddress
import os
import socket
from dataclasses import dataclass
from email.message import Message
from urllib.parse import urljoin, urlsplit

import urllib3

from app.infrastructure.document_parsing.errors import DocumentSourceError
from app.infrastructure.document_parsing.request_budget import request_timeout
from app.utils.operational_errors import BOUNDARY_ERRORS

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT_S = 15


@dataclass(frozen=True)
class FetchedPage:
    url: str
    title: str
    text: str


def _allow_private() -> bool:
    return (os.environ.get("XCAGI_KB_ALLOW_PRIVATE_URLS") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _public_dns_addresses(host: str) -> list[ipaddress.IPv4Address]:
    """Resolve only a public hostname when the OS returns exclusively synthetic IPs."""
    import dns.message
    import httpx2
    from email_validator import SPECIAL_USE_DOMAIN_NAMES

    if ("." not in host or not host.rpartition(".")[2].isalpha()
            or host.endswith(tuple("." + s for s in [
                *SPECIAL_USE_DOMAIN_NAMES, "lan", "home", "localdomain", "internal", "corp", "example", "private",
            ]))):
        raise DocumentSourceError("只允许解析公共服务域名")
    query = dns.message.make_query(host + ".", "A")
    # Fixed HTTPS resolver, no ambient proxy or redirection. Never send a URL,
    # device identity, credentials or the synthetic OS address to the resolver.
    try:
        with httpx2.Client(trust_env=False, timeout=4.0) as client, client.stream(
            "POST", "https://8.8.8.8/dns-query", content=query.to_wire(),
            headers={"Host": "dns.google", "Content-Type": "application/dns-message",
                     "Accept": "application/dns-message", "Accept-Encoding": "identity"},
            extensions={"sni_hostname": "dns.google"},
        ) as response:
            response.raise_for_status()
            wire = bytearray()
            for chunk in response.iter_raw():
                wire.extend(chunk)
                if len(wire) > 65535:
                    raise DocumentSourceError("公共域名解析响应超限")
        answer = dns.message.from_wire(bytes(wire))
        if query.is_response(answer):
            records = answer.resolve_chaining().answer
            return [ipaddress.IPv4Address(record.address) for record in records or ()]
    except (httpx2.HTTPError, dns.exception.DNSException, ValueError) as exc:
        raise DocumentSourceError("公共域名解析失败") from exc
    raise DocumentSourceError("公共域名解析响应不匹配")


def assert_public_http_url(url: str, *, public_probe: bool = False) -> str:
    """Validate every resolved address and return the numeric connection target."""
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise DocumentSourceError("URL 必须是有效的 http(s) 地址")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DocumentSourceError(f"域名无法解析：{parsed.hostname}") from exc
    addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    if public_probe and addresses and all(ip in ipaddress.ip_network("198.18.0.0/15") for ip in addresses):
        addresses = _public_dns_addresses(parsed.hostname)
    if not addresses:
        raise DocumentSourceError(f"域名无法解析：{parsed.hostname}")
    # ipaddress considers deprecated IPv6 site-local addresses global (RFC 3879).
    if (public_probe or not _allow_private()) and any(
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
        for ip in addresses
    ):
        raise DocumentSourceError(f"禁止抓取内网地址：{parsed.hostname}")
    return str(addresses[0])


def _read_limited(response) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.stream(64 * 1024, decode_content=True):
        request_timeout(TIMEOUT_S)
        total += len(chunk)
        if total > MAX_BYTES:
            raise DocumentSourceError(f"网页体积超过限制（>{MAX_BYTES // 1024 // 1024}MB）")
        chunks.append(chunk)
    return b"".join(chunks)


def extract_html_text(html: str, *, url: str = "", markdown: bool = False) -> tuple[str, str]:
    """从 HTML 提取 (正文, 标题)；无正文抛 ValueError。URL 导入与本地 HTML 共用。"""
    try:
        import trafilatura

        text = trafilatura.extract(
            html,
            url=url,
            include_comments=False,
            include_tables=True,
            favor_recall=True,
            output_format="markdown" if markdown else "txt",
        )
        meta = trafilatura.extract_metadata(html, default_url=url)
        title = str(getattr(meta, "title", "") or "")
    except BOUNDARY_ERRORS as exc:
        raise DocumentSourceError("网页正文提取失败") from exc
    if not text or not text.strip():
        raise DocumentSourceError("网页未提取到正文，可能是动态渲染页面")
    return text.strip(), title


def fetch_url_text(url: str) -> FetchedPage:
    """抓取网页并提取正文；失败抛 ValueError（调用方转 400）。"""
    current = url.strip()
    for _ in range(MAX_REDIRECTS + 1):
        request_timeout(TIMEOUT_S)
        address = assert_public_http_url(current)
        parsed = urlsplit(current)
        hostname = (parsed.hostname or "").encode("idna").decode("ascii")
        authority = f"[{hostname}]" if ":" in hostname else hostname
        if parsed.port is not None:
            authority = f"{authority}:{parsed.port}"
        # Prevent http.client from interpreting a numeric IPv6 suffix as a port.
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        # Pin the checked IP, while retaining the origin Host, TLS SNI and
        # certificate identity. Direct pools do not inherit environment proxies.
        pool = (
            urllib3.HTTPSConnectionPool(
                address,
                port=port,
                server_hostname=hostname,
                assert_hostname=hostname,
                cert_reqs="CERT_REQUIRED",
            )
            if parsed.scheme == "https"
            else urllib3.HTTPConnectionPool(address, port=port)
        )
        target = parsed.path or "/"
        if parsed.query:
            target += f"?{parsed.query}"
        try:
            with pool:
                response = pool.request(
                    "GET",
                    target,
                    timeout=request_timeout(TIMEOUT_S),
                    redirect=False,
                    retries=False,
                    preload_content=False,
                    headers={"Host": authority, "User-Agent": "XCAGI-KnowledgeBot/1.0"},
                )
                try:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location") or ""
                        if not location:
                            raise DocumentSourceError("重定向缺少 location")
                        current = urljoin(current, location)
                        continue
                    if response.status >= 400:
                        raise DocumentSourceError(f"网页返回 HTTP {response.status}")
                    raw = _read_limited(response)
                    content_type = Message()
                    content_type["content-type"] = response.headers.get("content-type", "")
                    html = raw.decode(
                        content_type.get_content_charset() or "utf-8", errors="replace"
                    )
                finally:
                    response.close()
        except (urllib3.exceptions.HTTPError, OSError, LookupError) as exc:
            raise DocumentSourceError("网页请求失败") from exc
        break
    else:
        raise DocumentSourceError("重定向次数过多")

    text, title = extract_html_text(html, url=current)
    return FetchedPage(url=current, title=title, text=text)
