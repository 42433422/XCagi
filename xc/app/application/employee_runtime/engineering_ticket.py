"""Read the one customer ticket admitted by the original management task.

The employee never receives a market token, customer identity or raw transcript.
No ticket is assigned, accepted, published, changed or closed by this reader.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.utils.operational_errors import RECOVERABLE_ERRORS

_ACTION = "read_assigned_ticket"
_EMPLOYEE = "top-architect"
_SOURCE = "customer_ticket_engineering_intake"
_FIELDS = {
    "source",
    "ticket_id",
    "ticket_no",
    "status",
    "lock_version",
    "title",
    "summary",
    "can_prepare_repair",
    "read_only",
}


def _ticket_id(payload: dict[str, Any]) -> int:
    architecture = payload.get("architecture")
    if (
        payload.get("action") != _ACTION
        or not isinstance(architecture, dict)
        or set(architecture) != {"ticket_id"}
        or type(architecture["ticket_id"]) is not int
        or not 0 < architecture["ticket_id"] < 2**63
    ):
        raise ValueError("研发读取仅支持原派工指定的单一工单")
    return architecture["ticket_id"]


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


def _checked_snapshot(value: Any, ticket_id: int) -> dict[str, Any]:
    """Reject a broadened or inconsistent response instead of handing it to a model."""
    if (
        not isinstance(value, dict)
        or set(value) != _FIELDS
        or value["source"] != _SOURCE
        or type(value["ticket_id"]) is not int
        or value["ticket_id"] != ticket_id
        or value["status"] not in ("open", "processing")
        or type(value["lock_version"]) is not int
        or value["lock_version"] < 0
        or value["can_prepare_repair"] is not (value["status"] == "processing")
        or value["read_only"] is not True
        or not isinstance(value["ticket_no"], str)
        or not value["ticket_no"].startswith("CS")
        or not 2 < len(value["ticket_no"]) <= 80
        or not isinstance(value["title"], str)
        or not 0 < len(value["title"]) <= 200
        or not isinstance(value["summary"], str)
        or not 0 < len(value["summary"]) <= 1600
    ):
        raise ValueError("原工单技术摘要回执不完整")
    return dict(value)


def engineering_ticket_action(employee_id: str, payload: Any) -> bool:
    if (
        employee_id != _EMPLOYEE
        or not isinstance(payload, dict)
        or set(payload) != {"action", "architecture"}
    ):
        return False
    try:
        _ticket_id(payload)
    except ValueError:
        return False
    return True


async def read_assigned_ticket(
    employee_id: str,
    task: str,
    payload: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    from app.application.employee_runtime.management_skills import (
        verify_management_call,
    )

    if not engineering_ticket_action(employee_id, payload):
        raise PermissionError("仅原研发员工可领取其派发的技术摘要，不支持混合动作")
    target = _ticket_id(payload)
    original = verify_management_call(employee_id, task, payload, context)
    if (
        not engineering_ticket_action(employee_id, original)
        or _ticket_id(original) != target
    ):
        raise PermissionError("工单与原派工不一致")
    receipt = await _read_snapshot(context, target)
    if (
        _ticket_id(verify_management_call(employee_id, task, payload, context))
        != target
    ):
        raise PermissionError("原派工授权已变化")
    return receipt


async def _read_snapshot(context: dict[str, Any], target: int) -> dict[str, Any]:
    from app.application.market_account import _proxy_json, session_market_token

    session_id = _session_for_actor(context)
    # Same session only. Never fall back to the latest admin/other accounts.
    token = session_market_token(session_id)
    if not token:
        raise PermissionError("原管理端市场账号授权不可用")
    result = await _proxy_json(
        "GET",
        f"/api/customer-service/tickets/{target}/engineering-intake",
        authorization=token,
        sensitive=True,
        retries=1,
        timeout=10,
    )
    receipt = _checked_snapshot(result, target)
    # A session change or changed task while awaiting the remote read is not a
    # valid receipt for the current invocation. No credential enters its result.
    if (
        _session_for_actor(context) != session_id
        or session_market_token(session_id) != token
    ):
        raise PermissionError("原派工或管理员授权已变化")
    return receipt


READ_FAILURES = (PermissionError, HTTPException) + RECOVERABLE_ERRORS


def verify_ticket_receipt(
    params: dict[str, Any], output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any] | None:
    """Only called after the original child/run reservation and output are verified."""
    from app.application.admin_control.solution_reception import _direct_readonly_fact
    from app.utils.async_runtime import run_coroutine_sync

    if not engineering_ticket_action(params["employee_id"], params.get("input")):
        return None
    observed = _direct_readonly_fact(params, output)
    if not observed or observed.get("status") != "ticket_read":
        return None
    try:
        target = _ticket_id(params["input"])
        receipt = _checked_snapshot(observed.get("ticket"), target)
        live = run_coroutine_sync(_read_snapshot(context, target))
    except READ_FAILURES:
        return None
    return receipt if receipt == live else None
