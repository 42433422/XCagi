"""Original management duty bridge; no report data or signing material enters the employee."""
from __future__ import annotations

import re
from typing import Any

from fastapi import HTTPException
from app.utils.operational_errors import RECOVERABLE_ERRORS

_ACTION = "review_release_clearance"
_EMPLOYEE = "security-secrets-guard"

def clearance_action(employee_id, payload):
    return (
        employee_id == _EMPLOYEE and isinstance(payload, dict)
        and set(payload) == {"action", "release_sha"}
        and payload["action"] == _ACTION
        and isinstance(payload["release_sha"], str)
        and bool(re.fullmatch(r"[a-f0-9]{40}", payload["release_sha"]))
    )

def _session_for_actor(context: dict[str, Any]) -> str:
    from app.db import HostSessionLocal
    from app.infrastructure.auth.agent_mod_scope import (
        _bound_actor,
        _checked_session,
        company_control_session,
        employee_admin,
    )

    actor = _bound_actor(context)
    binding = context["_actor_authorization"]
    market = binding["market_authorization"]
    owner = market["session_owner_id"]
    if (
        not employee_admin(context, actor)
        or not company_control_session(binding)
        or type(owner) is not int
        or owner < 1
        or market["account_owner_id"] not in (None, owner)
        or context.get("_mod_authorization")
        or context.get("mod_id")
        or context.get("active_mod_id")
    ):
        raise PermissionError("需要原管理端的有效管理员身份")
    with HostSessionLocal() as db:
        row = _checked_session(db, str(actor.id), row_id=binding["session_row_id"])
        if row.market_user_id != owner or not row.session_id:
            raise PermissionError("原管理端市场账号授权已变化")
        return str(row.session_id)



async def review_release_clearance(employee_id, task, payload, context):
    from app.application.employee_runtime.management_skills import verify_management_call
    from app.application.market_account import _proxy_json, session_market_token

    if not clearance_action(employee_id, payload):
        raise PermissionError("需要原审核任务的固定提交")
    original = verify_management_call(employee_id, task, payload, context)
    if original != payload:
        raise PermissionError("提交与原派工不一致")
    sha = payload["release_sha"]
    session_id = _session_for_actor(context)
    token = session_market_token(session_id)
    if not token:
        raise PermissionError("原管理端授权不可用")
    result = await _proxy_json(
        "POST", "/api/ops/self-maintenance/security-clearance",
        json_body={"release_sha": sha}, authorization=token, sensitive=True,
        retries=1, timeout=120,
    )
    if (
        _session_for_actor(context) != session_id
        or session_market_token(session_id) != token
        or verify_management_call(employee_id, task, payload, context) != original
    ):
        raise PermissionError("原派工授权已变化")
    return _checked_receipt(result, sha)


def _checked_receipt(result, sha):
    expected = {"source", "release_sha", "status", "security_run_id", "release_authorized",
                "internal_todo", "todo_owner", "todo_reference"}
    if (
        not isinstance(result, dict) or set(result) != expected
        or result["source"] != "official_release_security_verifier"
        or result["release_sha"] != sha or result["release_authorized"] is not False
        or result["status"] not in ("signed_report_unavailable", "verification_unavailable",
                                   "verified_security_report")
        or result["internal_todo"] != "recorded"
    ):
        raise ValueError("正式验签回执不可核验")
    verified = result["status"] == "verified_security_report"
    if (
        (verified and (
            not isinstance(result["security_run_id"], str)
            or not re.fullmatch(r"[1-9][0-9]*", result["security_run_id"])
        ))
        or (not verified and result["security_run_id"] is not None)
        or result["todo_owner"] != ("deploy-release-officer" if verified else _EMPLOYEE)
        or result["todo_reference"] != f"security-clearance:{sha}:" + (f"verified:{result['security_run_id']}" if verified else "request")
    ):
        raise ValueError("内部审核待办与固定提交不一致")
    return dict(result)

REVIEW_FAILURES = (PermissionError, HTTPException) + RECOVERABLE_ERRORS

def verify_clearance_receipt(params, output, context):
    from app.application.market_account import _proxy_json, session_market_token
    from app.utils.async_runtime import run_coroutine_sync

    if not clearance_action(params.get("employee_id"), params.get("input")):
        return None
    sha = params["input"]["release_sha"]
    try:
        data = output["data"]
        result = data["result"]
        item, = result["outputs"]
        fact = item["output"]
        if (
            output["success"] is not True or output["employee_id"] != _EMPLOYEE
            or data["success"] is not True or data["employee_id"] != _EMPLOYEE
            or result["handlers"] != ["direct_python"] or result["task"] != params["task"]
            or item["handler"] != "direct_python" or item["ok"] is not True
            or fact["ok"] is not True or fact["status"] != "clearance_review_recorded"
            or fact["read_only"] is not False or fact["side_effects"] != ["internal_review_todo"]
        ):
            return None
        receipt, = fact["evidence"]
        receipt = _checked_receipt(receipt, sha)
        sid = _session_for_actor(context)
        token = session_market_token(sid)
        if not token:
            return None
        live = run_coroutine_sync(_proxy_json(
            "GET", f"/api/ops/self-maintenance/security-clearance/{sha}",
            authorization=token, sensitive=True, retries=1, timeout=120,
        ))
        if _session_for_actor(context) != sid or session_market_token(sid) != token:
            return None
        return receipt if _checked_receipt(live, sha) == receipt else None
    except REVIEW_FAILURES + (KeyError, TypeError):
        return None
