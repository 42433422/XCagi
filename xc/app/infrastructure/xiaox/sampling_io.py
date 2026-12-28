"""Scoped I/O for a native sampling turn. No replay or tool execution policy here."""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from app.utils.operational_errors import BOUNDARY_ERRORS

from .transport import XiaoxTransportError


async def _no_redirect(response):
    # MCP 2.3 follows same-origin redirects itself, ignoring follow_redirects.
    if 300 <= response.status_code < 400:
        raise ValueError("Unexpected redirect from private MCP server")


@asynccontextmanager
async def _session(config, *, read_timeout=None):
    read_timeout = config.timeout_seconds if read_timeout is None else read_timeout
    try:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with (
            httpx2.AsyncClient(
                headers={"Authorization": "Bearer " + config.mcp_token},
                timeout=httpx2.Timeout(config.timeout_seconds, read=read_timeout),
                trust_env=False,
                follow_redirects=False,
                event_hooks={"response": [_no_redirect]},
            ) as client,
            streamable_http_client(config.mcp_url, http_client=client) as streams,
            ClientSession(*streams, read_timeout_seconds=read_timeout) as session,
        ):
            await session.initialize()
            yield session
    except BOUNDARY_ERRORS:
        raise XiaoxTransportError(
            "xiaox_mcp_failed", "Private MCP exchange failed", outcome_unknown=True
        ) from None


async def list_tools(config) -> list[dict]:
    async with _session(config) as session:
        from app.infrastructure.mcp.client import _list_all_tools

        return [
            tool.model_dump(mode="json", by_alias=True, exclude_none=True)
            for tool in await _list_all_tools(session)
            if tool.name in config.mcp_tools
        ]


async def call_tools(config, commands, sampler):
    """One SDK session for a single authorized group. Never retry interrupted reads."""
    if not commands or any(
        not isinstance(cmd, dict) or cmd.get("name") not in config.mcp_tools
        or not isinstance(cmd.get("arguments"), dict) or not isinstance(cmd.get("meta"), dict)
        for cmd in commands
    ):
        raise XiaoxTransportError(
            "xiaox_tool_contract_invalid", "Invalid scoped MCP call", outcome_unknown=True
        )

    async with _session(config, read_timeout=config.turn_timeout_seconds) as session:
        async def invoke(cmd):
            start = time.monotonic()
            reply = await session.call_tool(cmd["name"], cmd["arguments"], meta=cmd["meta"])
            payload = reply.model_dump_json(by_alias=True, exclude_none=True)
            sampler.settle(cmd["meta"]["callId"], payload, int((time.monotonic() - start) * 1000))

        async with asyncio.TaskGroup() as group:
            for command in commands:
                group.create_task(invoke(command))


async def _gateway_error(response: httpx.Response) -> str:
    # Return only a bounded machine code, never a provider body or credential.
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        if len(raw) + len(chunk) > 65536:
            break
        raw.extend(chunk)
    else:
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            body = None
        if isinstance(body, dict):
            for field in ("error", "detail"):
                entry = body.get(field)
                code = entry.get("code") if isinstance(entry, dict) else None
                if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_]{1,96}", code):
                    return code
    return f"model_gateway_http_{response.status_code}"


async def model_lines(config, body: str) -> AsyncIterator[str]:
    headers = {
        "Authorization": "Bearer " + config.provider_token,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    try:
        async with (
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(config.timeout_seconds, read=config.turn_timeout_seconds)
            ) as client,
            client.stream(
                "POST", config.provider_url.rstrip("/") + "/responses",
                headers=headers, content=body.encode("utf-8"),
            ) as response,
        ):
            if response.status_code != 200:
                raise XiaoxTransportError(
                    await _gateway_error(response), "Private model request failed", outcome_unknown=True
                )
            if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/event-stream":
                raise XiaoxTransportError(
                    "model_stream_invalid", "Expected a Responses event stream", outcome_unknown=True
                )
            async for line in response.aiter_lines():
                yield line
    except XiaoxTransportError:
        raise
    except BOUNDARY_ERRORS:
        raise XiaoxTransportError(
            "model_stream_interrupted", "Private model stream interrupted", outcome_unknown=True
        ) from None
