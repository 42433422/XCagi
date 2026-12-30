"""Domain-hosted shared services (debt19 migration)."""

from typing import Any


def service_success(**fields: Any) -> dict[str, Any]:
    return {"success": True, **fields}


def service_failure(**fields: Any) -> dict[str, Any]:
    return {"success": False, **fields}


def user_success(user: Any, *, session: dict[str, Any] | None = None) -> dict[str, Any]:
    profile = {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "role": user.role,
    }
    if session is None:
        return service_success(user=profile)
    return service_success(
        user=profile, session_id=session["session_id"], expires_at=session["expires_at"]
    )
