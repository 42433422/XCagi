"""User customer-service employee policy shared by MODstore and XCAGI."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

EMPLOYEE_ID = "user-customer-service-officer"
ASK_NUMBER = "请发送要查询的一个完整工单编号，我会核对后台状态。"


async def serve_turn(invoke: Callable[[str], Awaitable[bool]]) -> None:
    """The channel owns the operations and credentials. Stop after the first result."""
    for tool in ("cs_intake", "cs_status", "cs_answer"):
        if await invoke(tool):
            return


_STATUS_REQUEST = re.compile(r"查|进度|状态|处理到|处理完|怎么样|到哪|修好|解决|办好")
_FEATURE_REFERENCE = re.compile(r"工单(?:进度|状态)?(?:查询|查看)?(?:页面|按钮|入口|功能)")
_NUMBERLESS_QUERY = re.compile(
    r"(?:工单(?:的?(?:处理)?(?:进度|状态))|(?:查(?:询|一下|看|查)?|看一下|我的).{0,20}工单(?:的?(?:处理)?(?:进度|状态))?)[？?。\s]*$"
)
_TICKET_FOLLOWUP = re.compile(
    r"(?:请问|麻烦|请)?(?:帮我|我)?(?:刚才|之前|上次)?(?:提交|反馈|报修|说)?的?"
    r"(?:这|那|原)?[张个条]?(?:工单|问题|故障|反馈)[，, ]?(?:现在|目前|已经)?"
    r"(?:(?:处理得?怎么样|处理到哪一步|进度如何|状态如何)了?(?:呢|了没)?|(?:处理完|修好|解决|有结果|好)了?(?:没有|没|吗|呢|[？?]))[。？！!?]*"
)
_TICKET_NUMBER = re.compile(
    r"(?<![a-z0-9-])(?:c[disx]-?[a-f0-9][a-z0-9-]{1,61}|[0-9]{3,18})(?![a-z0-9-])",
    re.I | re.ASCII,
)
_LIFECYCLE_LABELS = frozenset({"已收到", "处理中", "有结果", "待补充", "待客户确认", "已完成"})
_TERMINAL_LABELS = {
    "closed": "已关闭",
    "rejected": "已拒绝",
    "cancelled": "已取消",
    "expired": "已过期不再处理",
}


def may_use_session_ticket(text: str) -> bool:
    """Never infer an implicit ticket if the user supplied several numbers."""
    text = text.strip()
    return not _TICKET_NUMBER.search(text) and bool(
        _TICKET_FOLLOWUP.fullmatch(text) or _NUMBERLESS_QUERY.search(text)
    )


def status_number(
    text: str, history: Callable[[], list[dict[str, Any]]] | None = None
) -> str | None:
    """Return None for other intents and an empty string for ambiguous requests."""
    text = text.strip()
    followup = bool(_TICKET_FOLLOWUP.fullmatch(text))
    if _TICKET_NUMBER.fullmatch(text) and (not text.isdigit() or len(text) >= 6):
        numbers = [text]
    elif followup or (
        "工单" in text
        and (
            _STATUS_REQUEST.search(text)
            or re.fullmatch(r"工单(?:号|编号)?\s*[:：]?\s*[A-Za-z0-9-]{3,64}", text, re.I)
        )
        and not _FEATURE_REFERENCE.search(text)
    ):
        numbers = list(dict.fromkeys(_TICKET_NUMBER.findall(text)))
    else:
        return None
    if history and may_use_session_ticket(text):
        # Never use a customer-typed number or a model guess as an implicit receipt.
        receipts = {
            m.group(1)
            for turn in history()
            if turn["role"] == "service"
            and turn["origin"] == "system"
            and (
                m := re.match(
                    r"(?:工单已受理，编号：|已登记原始反馈，市场工单 )([a-zA-Z0-9-]+)。",
                    turn["body"],
                )
            )
            and _TICKET_NUMBER.fullmatch(m.group(1))
        }
        if len(receipts) == 1:
            numbers = list(receipts)
    if len(numbers) != 1:
        if numbers or followup or _NUMBERLESS_QUERY.search(text):
            return ""
        return None
    number = numbers[0]
    if re.fullmatch(r"(?:CI[a-f0-9]{48}|CS[a-f0-9]{32})", number, re.I):
        number = number[:2].upper() + number[2:].lower()
    elif not number.isdigit():
        number = number.upper()
    return number


def status_reply(number: str, ticket: dict[str, Any]) -> str:
    label = _TERMINAL_LABELS.get(
        str(ticket.get("status")), str(ticket.get("lifecycle_label") or "")
    )
    if label in _LIFECYCLE_LABELS or label in _TERMINAL_LABELS.values():
        progress = ""
        if ticket.get("status") in ("open", "processing", "awaiting_customer"):
            if ticket.get("technical_progress") == "open":
                progress = "技术问题已登记，等待修复验证。"
            elif ticket.get("technical_progress") == "closed":
                progress = "技术问题已关闭，实际修复效果仍需复测。"
        return f"工单 {number} 当前为「{label}」。{progress}具体进度和待补充事项可在原工单查看。"
    return f"已找到工单 {number}，当前状态请打开原工单查看。"
