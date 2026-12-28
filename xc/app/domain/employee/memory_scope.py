"""V2 employee memory is private by default. Explicit sharing stays tenant-local."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from xcagi_core import (
    EMPLOYEE_MEMORY_PREFIX,
    employee_memory_owner,
    employee_run_source,
    memory_options,
)

from app.domain.employee.events import employee_enabled, option_name

has_employee_run_source = employee_run_source


def is_employee_memory_owner(owner: str) -> bool:
    """Legacy namespaces do not grant generic recall."""
    return isinstance(owner, str) and owner.isascii() and employee_memory_owner(owner)


@dataclass(frozen=True)
class MemoryScope:
    employee_id: str
    short_term_enabled: bool = True
    long_term_enabled: bool = True
    user_scoped: bool = True
    tenant_id: int | str | None = None

    def __post_init__(self) -> None:
        tenant = _positive_id(self.tenant_id)
        object.__setattr__(self, "tenant_id", int(tenant) if tenant else None)
        object.__setattr__(self, "employee_id", str(self.employee_id or "").strip())

    def scoped_user(self, user_id: Any) -> str:
        """Both private and shared memory require an authenticated tenant and actor."""
        return _positive_id(user_id) if self.tenant_id and self.employee_id else ""

    def long_term_index(self, user_id: Any = None) -> str:
        if not (owner := self.scoped_user(user_id)):
            return ""
        scope = [str(self.tenant_id), self.employee_id, "user" if self.user_scoped else "tenant"]
        if self.user_scoped:
            scope.append(owner)
        digest = hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()
        return f"{EMPLOYEE_MEMORY_PREFIX}{digest}"

    @classmethod
    def from_config(
        cls,
        employee_id: str,
        config: dict[str, Any] | None,
        *,
        tenant_id: int | str | None = None,
    ) -> MemoryScope:
        raw = config.get("memory") if isinstance(config, dict) else None
        mem = raw if isinstance(raw, dict) else {}
        long_term = mem.get("long_term")
        flags = memory_options(
            option_name(str(mem.get("type") or "session")),
            option_name(str(mem.get("scope") or "")),
            long_term is None or employee_enabled(long_term),
        )
        return cls(employee_id, *flags, tenant_id=tenant_id)


def _positive_id(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    text = str(value or "").strip()
    if not text.isdecimal():
        return ""
    number = int(text)
    return str(number) if number > 0 else ""


__all__ = ["MemoryScope"]
