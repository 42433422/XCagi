"""Customer messages and successful-delivery pipeline updates."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import TypeGuard

from app.domain.shared_services.wechat_delivery import _UnavailableWeChatSender, message_was_sent
from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_facts,
    execution_result_proven_not_executed,
)
from app.mod_sdk.errors import RECOVERABLE_ERRORS

from .customer_service_ports import (
    Environment,
    MessageSender,
    MessagingServices,
    Payload,
    PipelineRepository,
)
from .models import (
    ConnectedWelcomeBody,
    IntakeNoticeBody,
    WechatSendBody,
)


_LABELS = {
    "submitting": "正在提交，请勿重复发送",
    "accepted": "任务已受理，尚未核实排队或发送",
    "queued": "已排队，尚未核实发送",
    "unknown": "发送结果待核实，请核对原回执，勿重发",
    "sent": "渠道已发送，尚未读回原消息",
    "readback": "已读回原发送记录，客户尚未确认",
    "confirmed": "已读回原发送记录，客户已确认",
    "rejected": "提交被拒绝",
}


def _delivery_state(raw: Payload, uid: int, contact: str, text: str) -> str:
    rows = list(execution_result_envelopes(raw, include_execution=True))
    states = {
        str(row[k]).strip().lower()
        for row in rows
        for k in ("status", "execution_state", "delivery_state", "outcome")
        if k in row
    }
    expected = {"market_user_id": uid, "contact": contact, "text": text}
    uncertain = ("clicked", "timeout", "timed_out", "uncertain", "requires_reconciliation", "reconciliation_required")
    for row in rows:
        if any(row.get(k, v) != v for k, v in expected.items()) or any(row.get(k) for k in uncertain):
            return "unknown"
        if row is not raw and (
            row.get("queued") or row.get("error")
            or any(row.get(k) is False for k in ("success", "ok", "message_sent"))
        ):
            return "unknown"
    if (
        raw.get("message_sent") is False
        and not any(raw.get(k) for k in ("queued", "id", "request_id", "message_id"))
        and execution_result_proven_not_executed(raw)
    ):
        return "rejected"
    waiting, pending, unknown, reconcile = execution_result_facts(raw, include_execution=True)
    if unknown or waiting or states - {"accepted", "queued", "pending", "sent", "completed", "rejected"}:
        return "unknown"
    if raw.get("success") is not True or any(row.get("committed") is False for row in rows):
        return "unknown"
    if raw.get("error") or "rejected" in states or raw.get("ok") is False:
        return "unknown"
    if raw.get("queued") is True or "queued" in states:
        identifier = raw.get("id") or raw.get("request_id")
        return "queued" if isinstance(identifier, str) and identifier.strip() else "unknown"
    if raw.get("queued", False) is not False:
        return "unknown"
    if "accepted" in states or pending == "accepted" or raw.get("accepted") is True:
        return "accepted"
    if pending or reconcile:
        return "unknown"
    if not message_was_sent(raw):
        return "accepted" if "message_sent" not in raw else "unknown"

    def matches(row: object, direction: str) -> TypeGuard[Payload]:
        return (
            isinstance(row, dict)
            and row.get("direction") == direction
            and row.get("market_user_id") == uid
            and row.get("contact") == contact
            and isinstance(row.get("message_id"), str)
            and bool(row["message_id"].strip())
        )

    mid = raw.get("message_id")
    record, reply = raw.get("readback"), raw.get("confirmation")
    if not matches(record, "outbound") or record["message_id"] != mid or record.get("text") != text:
        return "sent"
    if (
        matches(reply, "inbound")
        and reply["message_id"] != mid
        and reply.get("reply_to") == mid
        and reply.get("confirmed") is True
    ):
        return "confirmed"
    return "readback"


def send_once(
    records: PipelineRepository,
    sender: MessageSender,
    uid: int,
    username: str,
    contact: str,
    text: str,
    *,
    purpose: str,
    on_sent: Callable[[Payload], None] | None = None,
) -> Payload:
    """Claim under the existing customer lock. Never hold it across the transport call."""
    key = sha256(json.dumps([purpose, contact, text]).encode()).hexdigest()

    def claim(doc: Payload) -> bool:
        receipts = doc.setdefault("outbound_receipts", {})
        if key in receipts or isinstance(sender, _UnavailableWeChatSender):
            return False
        receipts[key] = {"delivery_state": "submitting"}
        return True

    doc, claimed = records.mutate_pipeline(uid, claim, username=username)
    receipt = doc["outbound_receipts"].get(key)
    if receipt is None and isinstance(sender, _UnavailableWeChatSender):
        return {
            "success": False,
            "delivery_state": "rejected",
            "retryable": False,
            "data": {"success": False, "message_sent": False, "error": "未配置桌面发送服务"},
        }
    if claimed:
        try:
            result = sender.send_wechat_message(contact, text)
        except RECOVERABLE_ERRORS as exc:
            logging.getLogger(__name__).warning("Unresolved outbound receipt (%s)", type(exc).__name__)
            result = None
        raw = result if isinstance(result, dict) else {}
        state = _delivery_state(raw, uid, contact, text)
        receipt = {
            "delivery_state": state,
            **{
                k: raw[k]
                for k in ("id", "request_id", "message_id")
                if isinstance(raw.get(k), str) and raw[k].strip()
            },
        }

        if state == "confirmed":
            receipt["confirmation_id"] = raw["confirmation"]["message_id"]

        def settle(current: Payload) -> bool:
            receipts = current["outbound_receipts"]
            if receipts.get(key) != {"delivery_state": "submitting"}:
                raise ValueError("发送原单已变更，需核对回执")
            if state == "rejected":
                del receipts[key]
            else:
                receipts[key] = receipt
                if state in ("sent", "readback", "confirmed") and on_sent:
                    on_sent(current)
            return True

        records.mutate_pipeline(uid, settle, username=username)

    if not isinstance(receipt, dict) or receipt.get("delivery_state") not in _LABELS:
        receipt = {"delivery_state": "unknown"}
    state = receipt["delivery_state"]
    sent = state in ("sent", "readback", "confirmed")
    data = {
        **receipt,
        "success": sent,
        "message_sent": sent,
        "queued": state == "queued",
        "readback_verified": state in ("readback", "confirmed"),
        "recipient_confirmed": state == "confirmed",
        "detail": _LABELS[state],
    }
    execution = {"rejected": "failed", "unknown": "unknown"}.get(state, "pending")
    return {
        "success": sent,
        "data": data,
        "delivery_state": state,
        "message": _LABELS[state],
        "retryable": False,
        "replayed": not claimed,
        "reconciliation_required": state == "unknown",
        "error": _LABELS[state] if state in ("unknown", "rejected") else "",
        "execution_state": "completed" if sent else execution,
    }


@dataclass(frozen=True, eq=False)
class MessagingHandlers:
    services: MessagingServices
    records: PipelineRepository
    environment: Environment

    async def user_cs_wechat_send(self, body: WechatSendBody) -> Payload:
        uid = int(body.market_user_id)
        contact = body.contact_name.strip()
        if not contact:
            return {"success": False, "error": "请确认群名称"}
        message = body.message.strip()
        if not message:
            return {"success": False, "error": "请填写消息内容"}

        def connected(doc: Payload) -> None:
            if doc.get("stage") == "idle":
                doc["stage"] = "connected"

        return send_once(
            self.records,
            self.services.get_desktop_automation_service(),
            uid,
            body.username,
            contact,
            message,
            purpose="message",
            on_sent=connected,
        )

    async def user_cs_send_connected_welcome(self, body: ConnectedWelcomeBody) -> Payload:
        maybe_send_connected_welcome = self.services.maybe_send_connected_welcome
        uid = int(body.market_user_id)
        out = maybe_send_connected_welcome(
            uid, username=body.username, contact_name=body.contact_name.strip(), force=body.force
        )
        return {"success": bool(out.get("sent")), "data": out}

    async def user_cs_send_intake_notice(self, body: IntakeNoticeBody) -> Payload:
        maybe_send_intake_form_notice = self.services.maybe_send_intake_form_notice
        uid = int(body.market_user_id)
        out = maybe_send_intake_form_notice(
            uid,
            username=body.username,
            contact_name=body.contact_name.strip(),
            brief=body.brief.strip(),
            force=body.force,
        )
        return {"success": bool(out.get("sent")), "data": out}
