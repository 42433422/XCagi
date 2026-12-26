"""Website channels bind the same support employee to local, account-scoped operations."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from modstore_server.integrations.repository_packages import load_repository_module

logger = logging.getLogger(__name__)
Reply = dict[str, Any]
Operation = Callable[[], Awaitable[Reply]]
Status = Callable[[str], Awaitable[Reply]]
_SUBMIT = re.compile(r"(?:提交|创建|新建|登记|发起|开)(?:一[张个份])?(?:故障|售后|客服)?工单|报修")


async def serve_website_turn(
    message: str,
    *,
    answer: Operation,
    submit: Operation | None = None,
    lookup: Status | None = None,
    intake_required: bool = False,
) -> Reply:
    policy = load_repository_module("xcagi_common.customer_service")
    # A question about an earlier submission must not become a fresh intake.
    intake_required = intake_required or bool(
        re.match(rf"^\s*(?:请)?(?:帮我)?(?:{_SUBMIT.pattern})[：:]", message)
    )
    number = None if intake_required else policy.status_number(message)
    result = None

    async def invoke(tool: str) -> bool:
        nonlocal result
        if tool == "cs_intake":
            if number is not None or (not intake_required and not _SUBMIT.search(message)):
                return False
            if submit is None:
                result = _login("提交工单", "本次咨询尚未创建工单。")
            else:
                result = await submit()
        elif tool == "cs_status":
            if number is None:
                return False
            if lookup is None:
                result = _login("查询本人账号的工单进度", "")
            else:
                result = await lookup(number)
        elif tool == "cs_answer":
            result = await answer()
        else:
            raise ValueError("Unknown customer service tool")
        logger.info(
            "employee=%s channel=%s tool=%s",
            policy.EMPLOYEE_ID,
            "public" if submit is None else "account",
            tool,
        )
        return True

    await policy.serve_turn(invoke)
    if result is None:
        raise RuntimeError("Customer service employee did not finish the turn")
    return result


def _login(action: str, note: str) -> Reply:
    content = f"请登录[市场客服](/market/customer-service)后{action}。{note}"
    return {"success": True, "content": content, "message": content}


def status_for_owner(
    db, owner_id: int, session_id: int, number: str, text: str, target_id: int | None
) -> str:
    from modstore_server.customer_service_orchestrator import ticket_lifecycle_payload
    from modstore_server.models_cs import CustomerServiceTicket

    policy = load_repository_module("xcagi_common.customer_service")
    owned = db.query(CustomerServiceTicket).filter_by(user_id=owner_id)
    if not number:
        if not policy.may_use_session_ticket(text):
            return str(policy.ASK_NUMBER)
        scoped = owned.filter_by(session_id=session_id)
        if target_id is not None:
            scoped = scoped.filter_by(id=target_id)
        matches = scoped.limit(2).all()
        if len(matches) != 1:
            return str(policy.ASK_NUMBER)
        ticket = matches[0]
    else:
        if target_id is not None:
            owned = owned.filter_by(id=target_id)
        ticket = owned.filter_by(ticket_no=number).first()
        if ticket is None:
            return "当前账号下未查到该工单，请核对完整工单编号。"
    from modstore_server.customer_ticket_xiaox import customer_progress

    lifecycle = ticket_lifecycle_payload(ticket.status, ticket.decision_status)
    lifecycle["technical_progress"] = customer_progress(db, [ticket]).get(ticket.id)
    return str(policy.status_reply(ticket.ticket_no, {"status": ticket.status, **lifecycle}))
