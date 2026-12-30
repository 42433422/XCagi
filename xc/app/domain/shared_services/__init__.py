"""Domain-hosted shared services (debt19 migration)."""

from typing import Any


def service_success(**fields: Any) -> dict[str, Any]:
    return {"success": True, **fields}


def service_failure(**fields: Any) -> dict[str, Any]:
    return {"success": False, **fields}
