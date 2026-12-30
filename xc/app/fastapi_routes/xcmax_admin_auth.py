"""Shared authenticated-admin gate and audit actor resolution."""

from __future__ import annotations

import hashlib

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from app.fastapi_routes._route_helpers import route_failure


def require_admin_account_session(request: Request) -> JSONResponse | None:
    from app.application.session_account_meta import load_session_account_meta
    from app.fastapi_routes.domains.misc.helpers import _session_id_from_request

    sid = _session_id_from_request(request)
    if not sid:
        return route_failure(401, message="请先登录")
    meta = load_session_account_meta(sid, require_current_admin=True) or {}
    if meta.get("account_kind") != "admin":
        return route_failure(403, message="需要管理员账号登录后访问")
    return None


def require_market_admin_session(request: Request) -> JSONResponse | None:
    from app.application.desktop_admin_gate import (
        assert_desktop_allows_session,
        forbidden_payload,
        is_desktop_runtime,
        verified_console_read,
    )
    from app.application.session_account_meta import load_session_account_meta
    from app.fastapi_routes.domains.misc.helpers import _session_id_from_request

    if is_desktop_runtime():
        return None if verified_console_read(request) else JSONResponse(forbidden_payload(), status_code=403)

    sid = _session_id_from_request(request)
    if not sid:
        return route_failure(401, message="请先登录")
    meta = load_session_account_meta(sid, require_current_admin=True) or {}
    denied = assert_desktop_allows_session(meta, session_id=sid)
    if denied is not None:
        return JSONResponse(denied, status_code=403)
    if meta.get("account_kind") != "admin" or not meta.get("market_is_admin"):
        return route_failure(403, message="需要管理员账号登录后访问")
    return None


def admin_approver_from_session(request: Request) -> str:
    """Return an auditable actor derived only from the authenticated session."""

    from app.application.session_account_meta import load_session_account_meta
    from app.fastapi_routes.domains.misc.helpers import _session_id_from_request

    sid = _session_id_from_request(request)
    meta = load_session_account_meta(sid) if sid else {}
    for key in ("username", "market_username", "display_name"):
        value = str((meta or {}).get(key) or "").strip()
        if value:
            return value
    for key, prefix in (
        ("market_user_id", "market-admin"),
        ("local_user_id", "local-admin"),
    ):
        value = str((meta or {}).get(key) or "").strip()
        if value:
            return f"{prefix}:{value}"
    if sid:
        digest = hashlib.sha256(str(sid).encode("utf-8")).hexdigest()[:12]
        return f"admin-session:{digest}"
    return ""


def require_live_market_admin_session(request: Request) -> JSONResponse | None:
    """Bind privileged market operations to a live, non-impersonating administrator."""
    from app.application.desktop_admin_gate import (
        forbidden_payload,
        is_desktop_runtime,
        verified_console_read,
    )
    from app.application.session_account_meta import load_session_account_meta
    from app.infrastructure.auth.dependencies import get_logged_in_user, session_id_from_request

    if is_desktop_runtime() and not verified_console_read(request):
        return JSONResponse(forbidden_payload(), status_code=403)
    try:
        user = get_logged_in_user(request)
    except HTTPException as exc:
        return route_failure(exc.status_code, message="管理员登录已失效，请重新登录")
    denied = require_market_admin_session(request)
    if denied is not None:
        return denied
    meta = load_session_account_meta(session_id_from_request(request)) or {}
    if meta.get("local_user_id") != user.id:
        return route_failure(401, message="登录身份不一致")
    if meta.get("impersonating_market_user_id") is not None:
        return route_failure(403, message="请退出代管用户后执行此管理员操作")
    return None


require_platform_model_admin_session = require_live_market_admin_session


__all__ = [
    "require_live_market_admin_session",
    "admin_approver_from_session",
    "require_market_admin_session",
    "require_platform_model_admin_session",
]
