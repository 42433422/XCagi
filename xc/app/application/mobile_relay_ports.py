"""Narrow call contracts for device pairing and the authenticated relay task queue."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import wraps
from typing import Any, Concatenate, ParamSpec, Protocol, TypeVar, cast

from sqlalchemy.orm import Session

Payload = dict[str, Any]
Database = Callable[[], AbstractContextManager[Session]]
Schema = Callable[[Session], None]
Projection = Callable[[Payload], Payload]


class RelayInvalidPort(ValueError):
    """The desktop advertised an invalid local endpoint port."""


class RelayInvalidEndpoint(ValueError):
    """The desktop advertised an invalid renewal endpoint."""


class RelayTaskConflict(ValueError):
    """A stable request identity is already bound to a different relay task."""


class RelayDesktopOffline(ValueError):
    """No recent authenticated desktop poll permits a new business request."""


class DesktopAuthentication(Protocol):
    def __call__(self, db: Session, *, relay_id: str, desktop_token: str) -> Payload | None: ...


class DesktopOwnership(Protocol):
    def __call__(self, *, user_id: int, relay_id: str, presence_scope: str | None = None) -> bool: ...


class TaskReader(Protocol):
    def __call__(self, *, user_id: int, task_id: str) -> Payload | None: ...


class DesktopPublicKey(Protocol):
    def __call__(self, *, user_id: int, relay_id: str, presence_scope: str | None = None) -> str: ...


@dataclass(frozen=True)
class PairingPorts:
    database: Database
    ensure_tables: Schema
    fresh_pairing_code: Callable[[Session], str]
    desktop_for_token: DesktopAuthentication
    public_desktop: Projection
    public_base_url: str = ""


@dataclass(frozen=True)
class TaskPorts:
    database: Database
    ensure_tables: Schema
    desktop_belongs_to_user: DesktopOwnership
    desktop_public_key: DesktopPublicKey
    desktop_for_token: DesktopAuthentication
    public_desktop: Projection
    notify_task_creator: Callable[[Payload], None]
    get_task: TaskReader


_P = ParamSpec("_P")
_R = TypeVar("_R")
_C = TypeVar("_C")


def relay_method(
    component: str, method: Callable[Concatenate[_C, _P], _R]
) -> Callable[Concatenate[object, _P], _R]:
    """Expose only the named operation and inherit its signature and defaults."""
    @wraps(method)
    def forward(self: object, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        target = getattr(self, component)
        return cast(_R, getattr(target, method.__name__)(*args, **kwargs))

    return forward
