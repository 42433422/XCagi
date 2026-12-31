# mypy: disable-error-code="arg-type"
"""Persist replies in the original chat before a ticket has been submitted."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy.orm import Session

from modstore_server.account_license_plans import PERSONAL_PLAN_ID
from modstore_server.account_lifecycle import lifecycle_for_user
from modstore_server.customer_service_tools import audit, json_dumps, json_loads
from modstore_server.customer_ticket_disposition import has_linked_support_material
from modstore_server.customer_ticket_intake_review import IntakeReview, cached_intake_review
from modstore_server.models import User
from modstore_server.models_cs import (
    CustomerServiceMessage,
    CustomerServiceSession,
    CustomerServiceTicket,
)
from modstore_server.xiaoc_cs_ssot import public_after_sales_guide


def read_chat_assessment(
    db: Session, session_id: int, owner_id: int, report: str
) -> IntakeReview | None:
    replies = (
        db.query(CustomerServiceMessage)
        .filter_by(session_id=session_id, user_id=owner_id, role="assistant")
        .order_by(CustomerServiceMessage.id.desc())
        .limit(8)
        .all()
    )
    return cached_intake_review(report, (cast(str | None, reply.payload_json) for reply in replies))


# Only the immediately preceding, server-authored offer may authorize an internal
# intake. No generic "yes" from another session or unrelated question suffices.
_SUPPORT_CONSENT = re.compile(
    r"(?:可以|好|好的|同意|行|请处理|请帮我处理|请帮忙处理)"
    r"(?:[，, ]*(?:请处理|请帮我处理|请帮忙处理|麻烦你了))?[。！! ]*"
)
_SUPPORT_REQUEST = re.compile(r"请|麻烦|帮我|帮忙|能否|怎么办|怎么解决")
_SUPPORT_NO_INTAKE = re.compile(
    r"不愿|不想|拒绝|不用|无需|不必|不要|别|暂不|先不|不需要|只是问|仅咨询|假设|假如"
)
_SUPPORT_PRODUCT = re.compile(r"员工|软件|页面|系统|功能|按钮|导入|导出|XCAGI|XCMAX", re.I)
_SUPPORT_SYMPTOM = re.compile(r"失败|报错|打不开|闪退|卡死|白屏|黑屏|没反应|无法运行|无法调用|异常")
_SUPPORT_DETAIL = re.compile(r"重启|复现|错误码|提示|点击|按下|运行时|版本|测试环境")


def _offer_support_intake(text: str, review: IntakeReview | None) -> bool:
    from modstore_server.customer_service_employee import ticket_submission_blocked

    return bool(
        review
        and review.disposition == "actionable"
        and review.intent == "product_issue"
        and review.evidence_excerpt
        and review.evidence_excerpt in text
        and _SUPPORT_REQUEST.search(text)
        and _SUPPORT_PRODUCT.search(text)
        and _SUPPORT_SYMPTOM.search(text)
        and _SUPPORT_DETAIL.search(text)
        and not _SUPPORT_NO_INTAKE.search(text)
        and not ticket_submission_blocked(text)
    )


SupportOfferRenewal = tuple[int, str, IntakeReview]


def support_offer_followup(
    db: Session, *, session_id: int | None, owner_id: int, message: str
) -> tuple[str | None, str | None, SupportOfferRenewal | None]:
    if not session_id or not _SUPPORT_CONSENT.fullmatch(message.strip()):
        return None, None, None
    session = (
        db.query(CustomerServiceSession)
        .filter_by(id=session_id, user_id=owner_id, status="open")
        .with_for_update()
        .first()
    )
    if session is None:
        return None, None, None
    latest = (
        db.query(CustomerServiceMessage)
        .filter_by(session_id=session_id, user_id=owner_id)
        .order_by(CustomerServiceMessage.id.desc())
        .limit(2)
        .all()
    )
    if len(latest) != 2:
        return None, None, None
    offer, original = latest
    if offer.role != "assistant" or original.role != "user":
        return None, None, None
    payload = json_loads(offer.payload_json, {})
    text = str(original.content or "").strip()
    age = datetime.now(timezone.utc) - offer.created_at.replace(tzinfo=timezone.utc)
    if age < timedelta() or not isinstance(payload, dict):
        return None, None, None
    fresh = age <= timedelta(minutes=15)
    # A retry immediately after a server-authored receipt is a status read,
    # never a second intake. A different intervening topic breaks the adjacency.
    receipt = payload.get("support_intake_receipt")
    if isinstance(receipt, str) and _SUPPORT_CONSENT.fullmatch(text):
        if not fresh:
            return None, None, None
        ticket = (
            db.query(CustomerServiceTicket)
            .filter_by(
                ticket_no=receipt, session_id=session_id, user_id=owner_id, intent="product_issue"
            )
            .first()
        )
        return None, str(ticket.ticket_no) if ticket is not None else None, None
    marker = payload.get("support_intake_offer")
    if (
        not isinstance(marker, dict)
        or offer.ticket_id is not None
        or original.ticket_id is not None
    ):
        return None, None, None
    source = original
    if marker.get("renewed_confirmation_message_id") == original.id:
        if not _SUPPORT_CONSENT.fullmatch(text):
            return None, None, None
        source = (
            db.query(CustomerServiceMessage)
            .filter_by(
                id=marker.get("source_message_id"),
                session_id=session_id,
                user_id=owner_id,
                role="user",
                ticket_id=None,
            )
            .first()
        )
        if source is None:
            return None, None, None
    text = str(source.content or "").strip()
    review = read_chat_assessment(db, session_id, owner_id, text)
    if (
        marker.get("source_message_id") != source.id
        or marker.get("report_sha256") != hashlib.sha256(text.encode()).hexdigest()
        or not _offer_support_intake(text, review)
    ):
        return None, None, None
    if fresh:
        return text, None, None
    # Expired permission is never renewed by implication. Re-ask for the exact
    # previous report, preserving its server-authored assessment and source.
    existing = (
        db.query(CustomerServiceTicket.id)
        .filter_by(session_id=session_id, user_id=owner_id, closed_at=None)
        .first()
    )
    if existing is not None or review is None:
        return None, None, None
    return None, None, (int(source.id), text, review)


def _clear_after_sales_question(db: Session, user: User, text: str) -> tuple[str, str] | None:
    guide = public_after_sales_guide(text)
    if guide is None:
        return None
    if guide["topic"] == "company":
        return (guide["text"], guide["source"])
    if guide["topic"] == "install":
        license = lifecycle_for_user(db, user)
        if license.desktop_access and license.active_plan_id != PERSONAL_PLAN_ID:
            return ("我是小C。你当前账号有企业桌面使用权益。" + guide["text"], guide["source"])
        return (
            "我是小C。"
            + guide["text"]
            + "目前尚不能确认你的企业桌面权益，请告诉我购买的是哪个产品或订单号，我会帮你核对；不要另行购买。",
            guide["source"],
        )
    return ("我是小C。别着急。" + guide["text"] + "目前尚未建单，也未通知研发。", guide["source"])


def record_chat_only_reply(
    db: Session,
    *,
    original: CustomerServiceMessage,
    user: User,
    session: dict[str, Any],
    default_reply: str,
    intent: str,
    classified: dict[str, Any],
    extracted: dict[str, Any],
    reviewed_report: str | None,
    intake_review: IntakeReview | None,
    may_offer_confirmation: bool,
    support_receipt_number: str | None = None,
    support_offer_renewal: SupportOfferRenewal | None = None,
) -> dict[str, Any]:
    reply = default_reply
    payload: dict[str, Any] = {
        "ticket": None,
        "decision": None,
        "actions": [],
        "cards": [],
        "intent": classified,
        "intake_assessment": {},
    }
    if support_receipt_number:
        payload["support_intake_receipt"] = support_receipt_number
    if intake_review is not None and reviewed_report:
        payload["intake_assessment"] = {
            "report_sha256": hashlib.sha256(reviewed_report.encode()).hexdigest(),
            "review": intake_review.model_dump(),
        }
        if (
            may_offer_confirmation
            and intake_review.disposition in ("invalid", "out_of_scope")
            and reviewed_report == original.content
            and not has_linked_support_material(extracted)
        ):
            payload["intake_confirmation"] = {
                "source_message_id": original.id,
                "kind": intake_review.disposition,
            }
    if intake_review and intake_review.disposition != "actionable":
        review_note = {
            "invalid": "收到你说明的演练情景。",
            "out_of_scope": "这项问题超出平台客服处理范围。",
            "needs_review": "目前无法确认反馈的处理范围。",
        }[intake_review.disposition]
        if intake_review.disposition == "needs_review":
            reply = (
                f"我是小C。{review_note}你可以补充页面和错误原文；"
                "如需留存原文供管理员核实，请回复「提交工单」。本次仅登记待核实，不会启动自动处理。"
            )
        else:
            reply = f"我是小C。{review_note}如需留存原文供管理员核实，可以点击「提交工单」。"
    if intake_review is None or intake_review.disposition in ("needs_review", "actionable"):
        specific = _clear_after_sales_question(db, user, str(original.content))
        if specific is not None:
            reply, source = specific
            payload["knowledge_source"] = {
                "kind": "versioned_public_guide_projection",
                "source": source,
            }
    if (
        may_offer_confirmation
        and intent == "product_issue"
        and reviewed_report == original.content
        and _offer_support_intake(str(original.content), intake_review)
    ):
        payload["support_intake_offer"] = {
            "source_message_id": original.id,
            "report_sha256": hashlib.sha256(str(original.content).encode()).hexdigest(),
        }
        reply = "我是小C。收到你遇到的具体故障。我可以先替你登记内部客服工单，交给值班人员核实，是否同意？目前尚未建单或通知研发。"
    if support_offer_renewal is not None:
        source_id, report, original_review = support_offer_renewal
        payload["intake_assessment"] = {
            "report_sha256": hashlib.sha256(report.encode()).hexdigest(),
            "review": original_review.model_dump(),
        }
        payload["support_intake_offer"] = {
            "source_message_id": source_id,
            "report_sha256": hashlib.sha256(report.encode()).hexdigest(),
            "renewed_confirmation_message_id": original.id,
        }
        reply = (
            "我是小C。刚才的受理确认已超过15分钟，原故障还没有登记。"
            "我可以重新为你刚才报告的故障登记内部客服工单，是否同意？"
            "再次同意后我会告诉你工单编号。目前尚未建单或通知研发。"
        )
    db.add(
        CustomerServiceMessage(
            session_id=original.session_id,
            ticket_id=original.ticket_id,
            user_id=original.user_id,
            role="assistant",
            content=reply,
            payload_json=json_dumps(payload),
        )
    )
    audit(
        db,
        event_type="chat_only_reply",
        session_id=original.session_id,
        actor=user,
        detail={"intent": intent, "classified": classified, "extracted": extracted},
    )
    return {
        "ok": True,
        "session": session,
        "message": {"role": "assistant", "content": reply, "payload": payload},
        **{key: payload[key] for key in ("ticket", "decision", "actions", "cards", "intent")},
    }
