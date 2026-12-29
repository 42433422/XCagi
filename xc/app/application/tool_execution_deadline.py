"""Trusted invocation budget for cooperative I/O, not arbitrary-tool cancellation."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx
from xcagi_core import io_seconds

from app.utils.operational_errors import RECOVERABLE_ERRORS


@dataclass
class InvocationBudget:
    deadline: float
    uncertain: list[dict[str, str]] = field(default_factory=list)


_DEADLINE: ContextVar[InvocationBudget | None] = ContextVar("tool_execution_deadline", default=None)


def remaining_invocation_seconds(limit: float) -> float:
    """Clamp an I/O timeout to the inherited trusted invocation budget."""
    budget = _DEADLINE.get()
    return float(io_seconds(limit, budget.deadline - time.monotonic() if budget else math.inf))


def check_invocation_deadline() -> None:
    """Check only the trusted invocation scope, never a caller's context fields."""
    if not remaining_invocation_seconds(math.inf):
        raise TimeoutError("invocation deadline expired before dispatch")


def invocation_requires_reconciliation() -> bool:
    """Read trusted I/O uncertainty before an executor settles its durable claim."""
    budget = _DEADLINE.get()
    return bool(budget and (budget.uncertain or time.monotonic() > budget.deadline))


@contextmanager
def invocation_deadline(deadline: float) -> Iterator[InvocationBudget]:
    parent = _DEADLINE.get()
    budget = (
        InvocationBudget(min(parent.deadline, deadline), parent.uncertain)
        if parent
        else InvocationBudget(deadline)
    )
    token = _DEADLINE.set(budget)
    try:
        yield budget
    finally:
        _DEADLINE.reset(token)


def build_http_request(
    client_factory: Callable[..., Any] | None = None,
) -> Callable[..., Awaitable[dict[str, Any]]]:
    # Capture before employee coroutines move to a helper thread/event loop.
    invocation = _DEADLINE.get()

    async def request(method: str, url: str, **kw: Any) -> dict[str, Any]:
        owners = [owner for owner in (invocation, _DEADLINE.get()) if owner is not None]
        budget = None
        if owners:
            budget = io_seconds(math.inf, min(owner.deadline for owner in owners) - time.monotonic())
        if budget is not None and budget <= 0:
            return {"ok": False, "error": "invocation deadline expired", "outcome": "not_started"}
        dispatched = False

        def uncertain(kind: str) -> None:
            # Once dispatched, a transport failure cannot prove rollback.
            marker = {"kind": kind, "method": method}
            for owner in owners if dispatched else ():
                if marker not in owner.uncertain:
                    owner.uncertain.append(marker)

        try:
            async with asyncio.timeout(budget):
                async with (client_factory or httpx.AsyncClient)(
                    timeout=kw.pop("timeout", 30)
                ) as client:
                    dispatched = True
                    resp = await client.request(method, url, **kw)
                    try:
                        body = resp.json()
                    except RECOVERABLE_ERRORS:
                        body = resp.text
                    result = {
                        "ok": resp.is_success,
                        "status": resp.status_code,
                        "body": body,
                    }
                    if method.upper() not in {"GET", "HEAD", "OPTIONS"} and (
                        resp.status_code >= 500 or resp.status_code in {408, 429}
                    ):
                        uncertain("http_failure")
                        result.update(outcome="unknown", retryable=False)
                    return result
        except asyncio.CancelledError:
            uncertain("http_cancelled")
            raise
        except RECOVERABLE_ERRORS as exc:
            timed_out = isinstance(exc, (TimeoutError, httpx.TimeoutException))
            kind = (
                "http_timeout"
                if timed_out
                else "http_transport_error"
                if isinstance(exc, (httpx.TransportError, OSError))
                else "http_response_error"
            )
            uncertain(kind)
            return {
                "ok": False,
                "error": (
                    "HTTP request unavailable before dispatch"
                    if not dispatched
                    else "invocation deadline exceeded"
                    if timed_out
                    else "HTTP response unavailable"
                ),
                "outcome": "unknown" if dispatched else "not_started",
                "retryable": False,
            }

    return request


def build_http_helpers() -> tuple[
    Callable[..., Awaitable[dict[str, Any]]], Callable[..., Awaitable[dict[str, Any]]]
]:
    request = build_http_request()

    async def get(url: str, **kw: Any) -> dict[str, Any]:
        return await request("GET", url, **kw)

    async def post(url: str, json_body: Any = None, **kw: Any) -> dict[str, Any]:
        if json_body is not None:
            kw["json"] = json_body
        return await request("POST", url, **kw)

    return get, post
