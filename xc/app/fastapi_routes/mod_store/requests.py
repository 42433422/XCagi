"""JSON/form compatibility for Mod store commands."""

from __future__ import annotations

from fastapi import HTTPException, Request

from app.application.mod_store.projection import safe_text
from app.utils.operational_errors import RECOVERABLE_ERRORS


def request_owner_scope(request: Request) -> str:
    from app.application.tenant_workspace_prefs import resolve_workspace_owner_id
    from app.infrastructure.auth.dependencies import (
        get_logged_in_user,
        session_id_from_request,
    )

    if not session_id_from_request(request):
        return ""
    owner = resolve_workspace_owner_id(request, get_logged_in_user(request))
    if not owner:
        raise HTTPException(status_code=403, detail="无法确认工作区归属")
    return owner


async def body_value(request: Request, key: str, default: str = "") -> str:
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in content_type:
            data = await request.json()
            if isinstance(data, dict):
                return safe_text(data.get(key) or default)
            return default
        form = await request.form()
        return safe_text(form.get(key) or default)
    except RECOVERABLE_ERRORS:
        return default


async def request_payload(request: Request) -> dict[str, str]:
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in content_type:
            data = await request.json()
            return {str(k): safe_text(v) for k, v in data.items()} if isinstance(data, dict) else {}
        form = await request.form()
        return {str(k): safe_text(v) for k, v in form.items()}
    except RECOVERABLE_ERRORS:
        return {}
