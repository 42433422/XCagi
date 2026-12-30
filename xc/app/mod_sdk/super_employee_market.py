"""Optional super-employee surface cutover; never changes the core dispatcher.

The four existing SKU signed publications and anonymous catalog readback have
been verified. Market-only is the default; explicit "0" is the rollout rollback.
This module does not publish products, install entitlements or remove historical runs.
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import HTTPException

SUPER_MOD_TO_TOOL = {
    "xcagi-super-codex": "codex",
    "xcagi-super-cursor": "cursor_agent",
    "xcagi-super-claude": "claude_code",
    "xcagi-super-trae": "trae",
}
SUPER_CONTACT_TO_MOD = {
    f"{mod_id.removeprefix('xcagi-super-')}-super-employee": mod_id
    for mod_id in SUPER_MOD_TO_TOOL
}


def market_only_enabled() -> bool:
    """Use signed installation by default; only explicit rollback restores legacy shortcuts."""
    return os.environ.get("XCAGI_SUPER_EMPLOYEE_MARKET_ONLY", "1") != "0"


def _installation_request(request: Any) -> Any:
    """Adapt only a verified mobile admin bearer to the same host session gate."""
    if not str(getattr(getattr(request, "url", None), "path", "")).startswith("/api/mobile/v1/"):
        return request
    authorization = request.headers.get("Authorization") or ""
    if not authorization.startswith("Bearer "):
        return request
    from fastapi import Request

    from app.infrastructure.auth.mobile_session import ADMIN_ACCOUNT_KINDS, current_mobile_admin
    from app.security.mobile_jwt import verify_mobile_jwt

    claims = verify_mobile_jwt(authorization[7:].strip()) or {}
    sid = claims.get("session_id")
    if (
        claims.get("typ") != "access"
        or str(claims.get("account_kind") or "").strip().lower() not in ADMIN_ACCOUNT_KINDS
        or not isinstance(sid, str)
        or current_mobile_admin(claims.get("user_id"), sid) is None
    ):
        raise HTTPException(403, "当前管理端会话授权已失效")
    # The normal host gate independently rechecks the live session, signed install
    # and current entitlement. Ignore conflicting caller-provided session headers.
    scope = dict(request.scope)
    headers = [
        (k, v) for k, v in scope["headers"]
        if k.lower() not in {b"authorization", b"x-session-id", b"cookie"}
    ]
    headers.append((b"x-session-id", sid.encode("utf-8")))
    scope["headers"] = headers
    return Request(scope)


def visible_super_employee_ids(request: Any) -> frozenset[str]:
    """Caller has already verified management identity; each Mod remains owner-scoped."""
    if not market_only_enabled():
        return frozenset(SUPER_CONTACT_TO_MOD)
    from app.mod_sdk.runtime_frontend import authorized_runtime

    visible = set()
    try:
        request = _installation_request(request)
    except HTTPException:
        return frozenset()
    for contact, mod_id in SUPER_CONTACT_TO_MOD.items():
        try:
            authorized_runtime(request, mod_id)
        except HTTPException:
            continue
        visible.add(contact)
    return frozenset(visible)


def require_super_install(request: Any, tool: str) -> None:
    """Legacy clients cannot create new work after the owner's Mod is revoked."""
    if not market_only_enabled():
        return
    from app.mod_sdk.runtime_frontend import authorized_runtime

    mod_id = SUPER_CONTACT_TO_MOD.get(f"{tool}-super-employee")
    if not mod_id:
        raise HTTPException(403, "未知超级员工")
    authorized_runtime(_installation_request(request), mod_id)


def filter_group_candidates(request: Any, candidates: list[dict], *, admin: bool) -> list[dict]:
    if not market_only_enabled():
        return candidates
    visible = visible_super_employee_ids(request) if admin else frozenset()
    return [
        {**row, "mod_id": SUPER_CONTACT_TO_MOD[row["employee_id"]]}
        if row.get("employee_id") in SUPER_CONTACT_TO_MOD else row
        for row in candidates
        if row.get("employee_id") not in SUPER_CONTACT_TO_MOD or row["employee_id"] in visible
    ]


def required_group_member_mod(request: Any, employee_id: str, supplied: str, *, admin: bool) -> str:
    if not market_only_enabled() or employee_id not in SUPER_CONTACT_TO_MOD:
        return supplied
    if not admin or employee_id not in visible_super_employee_ids(request):
        raise HTTPException(403, "该超级员工尚未安装或权益已撤销")
    return SUPER_CONTACT_TO_MOD[employee_id]


def require_group_members_installed(request: Any, members: set[str], *, admin: bool) -> None:
    if market_only_enabled() and members:
        visible = visible_super_employee_ids(request) if admin else frozenset()
        if not members.issubset(visible):
            raise HTTPException(403, "群内有未安装或已撤权的超级员工；请先移除该成员，历史保留")


def group_install_denial(context: dict[str, Any], params: dict[str, Any]) -> dict[str, Any] | None:
    """Revalidate the sealed host session and signed optional package at group execution.

    Non-group core and independently authorised factory execution keep their
    existing contracts. Only original canonical group parameters select the gate.
    """
    options = params.get("options") or {}
    if (not market_only_enabled() or not options.get("group_id")
            or params.get("scope") == "factory"):
        return None
    mod_id = next((mid for mid, tool in SUPER_MOD_TO_TOOL.items()
                   if tool == params.get("tool")), None)
    if mod_id is None:
        return None
    from app.application.tools.mod_tool_registry import _request
    from app.mod_sdk.runtime_frontend import authorized_runtime
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    try:
        # The existing Mod tool adapter obtains the actual login session from
        # the live sealed actor, not a caller field or a saved HTTP credential.
        authorized_runtime(_request(context), mod_id)
    except (HTTPException, PermissionError) + RECOVERABLE_ERRORS:
        return {
            "success": False, "error_code": "super_employee_install_required",
            "message": "该超级员工尚未安装或权益已撤销；原工单保留",
            "execution_state": "not_started", "execution_started": False,
            "retryable": False,
        }
    return None
