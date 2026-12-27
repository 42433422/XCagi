"""Lazy host SDK exports for bundled Mods; avoid initializing unrelated services."""

from __future__ import annotations

from importlib import import_module
from types import MappingProxyType
from typing import Any

from xcagi_core import host_services as _host_services

_EXPORTS = MappingProxyType(_host_services())
del _host_services, MappingProxyType

__all__: list[str] = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
    module = import_module(module_name)
    return getattr(module, attribute) if attribute else module


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
