"""Autonomous replies and authenticated ticket intake in the enterprise IM thread."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from contextlib import contextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.application.customer_service_agent import EmployeeReviewFailed, draft_support_reply
from app.db import HostSessionLocal, get_host_engine
from app.db.models.im import ImCustomerServiceAutomationState, ImMessage
from app.db.models.user import User
from app.domain.shared_services.kellai_copilot_llm import KellaiCopilotError
from app.domain.shared_services.user_cs_employee_runner import EMPLOYEE_MOD_ID, serve_customer_turn
from app.mod_sdk.employee_tools.customer_service import SupportTurn
from app.node_role import company_platform_host
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.time import utc_now_naive

if TYPE_CHECKING:
    from app.infrastructure.rag.citation_tracker import CitationTracker
    from app.infrastructure.rag.hybrid_retriever import RetrievedChunk

logger = logging.getLogger(__name__)
_COMPLETION_ERRORS: tuple[type[Exception], ...] = (
    KellaiCopilotError,
    EmployeeReviewFailed,
) + RECOVERABLE_ERRORS

_TRANSFER_PHRASES = (
    "转人工",
    "人工客服",
    "找人工",
    "真人客服",
    "人工服务",
    "人工处理",
)
_TRANSFER_NEGATIONS = ("不要转人工", "不用转人工", "无需人工")
_HIGH_RISK_PHRASES = (
    "退款",
    "退费",
    "赔偿",
    "投诉",
    "合同",
    "报价",
    "付款",
    "支付",
    "发票",
    "法律",
    "隐私",
    "数据删除",
    "注销账号",
    "安全事故",
    "权益变更",
    "套餐变更",
    "永久套餐",
    "续费",
    "定制承诺",
)
RETRY_DELAY_SECONDS = 30
_RETRY_LIMIT = 3
_ALLOWED_MODES = {"ai", "human"}
_ISSUE_DESCRIPTION_PROMPT = "请说明要登记的故障现象；暂未建立工单。"


def _enabled() -> bool:
    raw = os.environ.get("XCAGI_ENTERPRISE_CS_AI_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _audit(*, actor: int | str | None, action: str, payload: dict[str, Any]) -> None:
    try:
        from app.mod_sdk.audit import write_audit_event

        write_audit_event(actor=actor, action=action, payload=payload)
    except RECOVERABLE_ERRORS:
        logger.debug("enterprise CS audit unavailable", exc_info=True)


def _grounded(query: str, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
    from app.application.dataset_rag.retrieval_policy import (
        evidence_grounding,
        resolve_min_relevance,
    )

    threshold = resolve_min_relevance(None)
    return [chunk for chunk in chunks if evidence_grounding(query, [chunk]) >= threshold]


async def retrieve_product_knowledge(query: str) -> CitationTracker:
    """Use the configured public dataset exclusively; otherwise use the shipped public guide."""
    from app.infrastructure.rag.citation_tracker import CitationTracker

    query = query.strip()[:2000]
    if not query:
        return CitationTracker([])
    key = os.getenv("XCAGI_ENTERPRISE_CS_KB_KEY", "").strip()
    if key:
        evidence = await asyncio.to_thread(_published_dataset, key, query)
        # A revoked key, an unavailable dataset or an ungrounded result must not
        # silently switch the configured knowledge authority to another index.
        return evidence if evidence is not None else CitationTracker([])

    from app.infrastructure.rag.enterprise_cs_knowledge import retrieve_public_product_guide

    return CitationTracker(_grounded(query, retrieve_public_product_guide(query)))


def _published_dataset(key: str, query: str) -> CitationTracker | None:
    from app.application.dataset_rag.models import _dict_to_retrieved_chunk
    from app.application.dataset_rag_app_service import get_dataset_rag_app_service
    from app.infrastructure.rag.citation_tracker import CitationTracker
    from app.infrastructure.rag.enterprise_cs_knowledge import is_product_url

    try:
        result = get_dataset_rag_app_service().public_query(
            api_key=key,
            query=query,
            top_k=3,
            metadata_filter={"visibility": "public"},
        )
    except RECOVERABLE_ERRORS:
        logger.warning("Enterprise CS product knowledge unavailable")
        return None
    if result.get("success") is not True or result.get("answer_grounded") is not True:
        return None

    chunks = [
        _dict_to_retrieved_chunk(row)
        for row in result["chunks"]
        if row.get("text")
        and (row.get("metadata") or {}).get("visibility") == "public"
        and is_product_url(str(row.get("source_url") or ""))
    ]
    grounded = _grounded(query, chunks)
    return CitationTracker(grounded) if grounded else None


class EnterpriseCsAutomationService:
    def __init__(self, db: Session):
        self._db = db

    def _state(
        self, conversation_id: int, *, create: bool
    ) -> ImCustomerServiceAutomationState | None:
        row = self._db.get(ImCustomerServiceAutomationState, int(conversation_id))
        if row is not None or not create:
            return row
        row = ImCustomerServiceAutomationState(
            conversation_id=int(conversation_id),
            mode="ai",
            status="ai_active",
        )
        self._db.add(row)
        self._db.commit()
        self._db.refresh(row)
        return row

    def public_state(self, conversation_id: int) -> dict[str, Any]:
        row = self._state(conversation_id, create=False)
        legacy_pending = row is not None and row.status == "human_pending"
        return {
            "cs_mode": str(row.mode if row and not legacy_pending else "ai"),
            "cs_status": "ai_unresolved"
            if legacy_pending
            else "ai_waiting_session"
            if row and row.status == "ai_intake_waiting_session"
            else str(row.status if row else "ai_active"),
            "cs_transfer_reason": str(row.transfer_reason if row else ""),
            "cs_summary": str(row.summary if row else ""),
            "cs_last_operator_user_id": row.last_operator_user_id if row else None,
        }

    def is_enterprise_cs_conversation(self, conversation_id: int, customer_user_id: int) -> bool:
        from app.application.im_app_service import ImApplicationService

        svc = ImApplicationService(self._db)
        cs_id = svc.enterprise_cs_user_id()
        if cs_id is None or int(cs_id) == int(customer_user_id):
            return False
        member_ids = svc._member_user_ids(int(conversation_id))
        return int(cs_id) in member_ids and int(customer_user_id) in member_ids

    def set_mode(
        self,
        conversation_id: int,
        mode: str,
        *,
        operator_user_id: int,
        reason: str = "",
    ) -> dict[str, Any]:
        normalized = str(mode or "").strip().lower()
        if normalized not in _ALLOWED_MODES:
            raise ValueError("客服接待模式无效")
        row = self._state(conversation_id, create=True)
        if row is None:
            raise ValueError("客服会话不存在")
        row.mode = normalized
        row.status = "human_active" if normalized == "human" else "ai_active"
        row.transfer_reason = (reason or "")[:1000] if normalized == "human" else ""
        row.last_operator_user_id = int(operator_user_id)
        if normalized == "ai":
            row.consecutive_failures = 0
        self._db.commit()
        _audit(
            actor=operator_user_id,
            action=f"enterprise_cs.{normalized}_mode.enabled",
            payload={
                "conversation_id": int(conversation_id),
                "reason": row.transfer_reason,
            },
        )
        return self.public_state(conversation_id)

    def note_manual_reply(self, conversation_id: int, *, operator_user_id: int) -> None:
        self.set_mode(
            conversation_id,
            "human",
            operator_user_id=operator_user_id,
            reason="管理员已人工回复",
        )

    def _passive_manual_is_idle(self, conversation_id: int, row: ImCustomerServiceAutomationState) -> bool:
        if (row.transfer_reason or "") != "管理员已人工回复":
            return False
        raw = (os.environ.get("XCAGI_ENTERPRISE_CS_MANUAL_IDLE_SECONDS") or "120").strip()
        try:
            limit = max(0.0, float(raw))
        except ValueError:
            limit = 120.0
        last_manual_at = self._db.scalar(
            select(func.max(ImMessage.created_at)).where(
                ImMessage.conversation_id == conversation_id,
                ImMessage.origin == "manual",
            )
        )
        if last_manual_at is None:
            return True
        return (utc_now_naive() - last_manual_at).total_seconds() >= limit

    def _transcript(self, conversation_id: int, cs_id: int) -> list[dict[str, Any]]:
        from app.application.im_app_service import ImApplicationService

        messages = ImApplicationService(self._db).list_messages(
            int(conversation_id), int(cs_id), limit=24
        )
        return [
            {
                "id": int(item.get("id") or 0),
                "role": (
                    "service" if int(item.get("sender_user_id") or 0) == int(cs_id) else "customer"
                ),
                "origin": str(item.get("origin") or "user"),
                "body": str(item.get("body") or "")[:1200],
                "created_at": str(item.get("created_at") or ""),
            }
            for item in messages
            if str(item.get("body") or "").strip()
        ]

    def _finish(
        self,
        row: ImCustomerServiceAutomationState,
        message_id: int,
        reply: str,
        *,
        action: str,
        summary: str = "",
        reason: str = "",
        reviewed_sources: int = 0,
    ) -> dict[str, Any]:
        from app.application.im_app_service import ImApplicationService

        # Lock and recheck after model I/O. The IM send commits the reply and
        # this watermark together, so replay cannot send a second reply.
        locked = self._db.scalar(
            select(ImCustomerServiceAutomationState)
            .where(ImCustomerServiceAutomationState.conversation_id == row.conversation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None or locked.mode != "ai" or locked.last_customer_message_id >= message_id:
            return {"handled": False, "reason": "superseded"}
        row = locked
        row.last_customer_message_id = message_id
        row.consecutive_failures = 0
        row.status = "ai_unresolved" if action == "unresolved" else "ai_active"
        row.summary = summary[:2000]
        row.transfer_reason = reason[:1000]
        cid = row.conversation_id
        service = ImApplicationService(self._db)
        sent = service.cs_reply(
            cid,
            reply,
            origin="system" if action == "unresolved" else "ai",
        )
        message = sent["message"]
        if action != "unresolved":
            row.last_ai_message_id = int(message["id"])
            self._db.commit()
            cs_id = service.enterprise_cs_user_id()
            if cs_id:
                try:
                    service.mark_read(cid, cs_id, message_id, record_sync=False)
                except RECOVERABLE_ERRORS:
                    logger.debug("AI handled message mark-read failed", exc_info=True)
        _audit(
            actor="enterprise-cs-ai",
            action=f"enterprise_cs.{action}",
            payload={
                "conversation_id": cid,
                "customer_message_id": message_id,
                "reply_message_id": int(message["id"]),
                **(
                    {"employee_id": EMPLOYEE_MOD_ID, "reviewed_sources": reviewed_sources}
                    if reviewed_sources
                    else {}
                ),
            },
        )
        return {"handled": True, "action": action, "message": message, **self.public_state(cid)}

    def _retry(self, row: ImCustomerServiceAutomationState, message_id: int) -> dict[str, Any]:
        self._db.refresh(row)
        if row.mode != "ai" or row.last_customer_message_id >= message_id:
            return {"handled": False, "reason": "superseded"}
        failures = row.consecutive_failures + 1 if row.status == "ai_retrying" else 1
        if failures >= _RETRY_LIMIT:
            return self._finish(
                row,
                message_id,
                "客服服务暂时无法完成此请求。你可以稍后再次发送问题。",
                action="unresolved",
                reason="AI服务暂时不可用",
            )
        row.consecutive_failures = failures
        row.status = "ai_retrying"
        row.transfer_reason = "AI服务暂时不可用，系统会自动重试"
        self._db.commit()
        return {"handled": True, "action": "retry", **self.public_state(row.conversation_id)}

    def _wait_for_customer_session(self, row: ImCustomerServiceAutomationState) -> dict[str, Any]:
        if row.mode == "ai":
            row.status = (
                "ai_intake_waiting_session"
                if row.status in {"ai_intake_pending", "ai_intake_waiting_session"}
                else "ai_waiting_session"
            )
            self._db.commit()
        return {"handled": False, "reason": "customer_session_required"}

    async def _receive_explicit_issue(
        self,
        conversation_id: int,
        customer_user_id: int,
        message_id: int,
        text: str,
        market_token: str,
        *,
        readback_only: bool = False,
        processed_through: int = 0,
        state: ImCustomerServiceAutomationState | None = None,
        defer_missing_credential: bool = False,
    ) -> dict[str, Any] | None:
        from app.application.client_product_issue_intake import (
            _PLAIN_INTAKE_RE,
            _bare_intake,
            _plain_intake_match,
            issue_intake_excluded,
            looks_like_issue_report,
            market_ticket_followup_reply,
            needs_fault_details,
            receive_pending_report,
        )
        from app.application.im_app_service import ImApplicationService

        if not looks_like_issue_report(text, awaiting_description=True):
            return None
        if not _plain_intake_match(text):
            previous = self._db.scalar(
                select(ImMessage)
                .where(ImMessage.conversation_id == conversation_id, ImMessage.id < message_id)
                .order_by(ImMessage.id.desc())
                .limit(1)
            )
            if not (
                previous is not None
                and previous.origin == "system"
                and previous.sender_user_id
                == ImApplicationService(self._db).enterprise_cs_user_id()
                and previous.body == _ISSUE_DESCRIPTION_PROMPT
            ):
                return None

        def normalized(value: str) -> str:
            return re.sub(
                r"^(?:请|帮我|给我|麻烦|[:：\s])+", "", _PLAIN_INTAKE_RE.sub("", value)
            ).strip()

        prior = self._db.scalars(
            select(ImMessage)
            .where(
                ImMessage.conversation_id == conversation_id,
                ImMessage.sender_user_id == customer_user_id,
                ImMessage.id < message_id,
            )
            .order_by(ImMessage.id.desc())
            .limit(24)
        ).all()
        report, source_id = text, message_id
        if _bare_intake(text):
            report = ""
            for item in prior:
                if _bare_intake(item.body):
                    continue
                if (
                    not needs_fault_details(item.body)
                    and not issue_intake_excluded(item.body)
                    and (
                        looks_like_issue_report(item.body)
                        or re.search(r"软件|页面|界面|客户端|卡死|断连", item.body)
                    )
                ):
                    report, source_id = item.body, item.id
                break
        if any(phrase in report for phrase in _HIGH_RISK_PHRASES):
            return None
        # Keep market-owner/conversation provenance distinct from a desktop tenant.
        report = normalized(report)
        readback_only = readback_only or any(
            item.id <= processed_through
            and _plain_intake_match(item.body)
            and (normalized(item.body) == report or item.id >= source_id)
            for item in prior
        )
        owner = self._db.get(User, customer_user_id)
        market_owner_id = int(getattr(owner, "market_user_id", 0) or 0)
        result: dict[str, Any] = {}
        if not report or needs_fault_details(report):
            reply = _ISSUE_DESCRIPTION_PROMPT
        else:
            if (
                market_owner_id
                and not market_token
                and state is not None
                and defer_missing_credential
            ):
                return self._wait_for_customer_session(state)
            if market_owner_id and market_token:
                # Preserve the authenticated intake lane's write fence.
                # A retry after an uncertain POST only looks up the receipt.
                if state is not None and state.mode == "ai" and not readback_only:
                    state.status = "ai_intake_pending"
                    self._db.commit()
                digest = hashlib.sha256(report.encode()).hexdigest()
                source_ref = f"enterprise-cs:{market_owner_id}:{conversation_id}:{digest}"
                result = await receive_pending_report(
                    market_token,
                    report,
                    ["expected_behavior", "actual_behavior"],
                    source_ref=source_ref,
                    readback_only=readback_only,
                )
            if result.get("state") == "RECEIVED" and result.get("owner_ticket_no"):
                reply = f"工单已受理，编号：{result['owner_ticket_no']}。后续可在原工单补充截图和复现步骤；受理不代表故障已确认或修复。"
            else:
                reply = market_ticket_followup_reply(result) or (
                    "暂无法确认工单受理结果，请先查看当前账号的问题工单处理结果，勿重复提交。"
                )
        existing = self._db.scalar(
            select(ImMessage)
            .where(
                ImMessage.conversation_id == conversation_id,
                ImMessage.origin == "system",
                ImMessage.body == reply,
                ImMessage.id > message_id,
            )
            .order_by(ImMessage.id.desc())
            .limit(1)
        )
        if state is not None:
            state.last_customer_message_id = message_id
            if state.mode == "ai":
                state.status = (
                    "ai_active"
                    if not report or result.get("state") == "RECEIVED"
                    else "ai_unresolved"
                )
                state.consecutive_failures = 0
                state.transfer_reason = "" if state.status == "ai_active" else "暂无法确认受理结果"
        sent = (
            None
            if existing
            else ImApplicationService(self._db)
            .cs_reply(
                conversation_id,
                reply,
                origin="system",
            )
            .get("message")
        )
        self._db.commit()
        return {
            "handled": True,
            "action": "issue_intake",
            "intake": result,
            "message": sent,
            **self.public_state(conversation_id),
        }

    async def handle_customer_message(
        self,
        *,
        conversation_id: int,
        customer_user_id: int,
        message_id: int,
        body: str,
        market_token: str = "",
        defer_missing_credential: bool = False,
    ) -> dict[str, Any]:
        if not self.is_enterprise_cs_conversation(conversation_id, customer_user_id):
            return {"handled": False, "reason": "not_enterprise_cs"}
        message = self._db.get(ImMessage, int(message_id))
        if (
            message is None
            or message.conversation_id != conversation_id
            or message.sender_user_id != customer_user_id
            or message.origin != "customer"
        ):
            return {"handled": False, "reason": "invalid_customer_message"}
        body = message.body
        row = self._state(conversation_id, create=True)
        if row is None:
            return {"handled": False, "reason": "state_unavailable"}
        if int(row.last_customer_message_id or 0) >= int(message_id):
            return await self._receive_explicit_issue(
                conversation_id,
                customer_user_id,
                message_id,
                body,
                market_token,
                readback_only=True,
            ) or {"handled": False, "reason": "duplicate"}

        async def intake():
            processed_through = int(row.last_customer_message_id or 0)
            return await self._receive_explicit_issue(
                conversation_id,
                customer_user_id,
                message_id,
                body,
                market_token,
                readback_only=row.status in {"ai_intake_pending", "ai_intake_waiting_session"},
                processed_through=processed_through,
                state=row,
                defer_missing_credential=defer_missing_credential,
            )

        async def status():
            if row.mode == "human" and self._passive_manual_is_idle(conversation_id, row):
                row.mode = "ai"
                row.status = "ai_active"
                row.consecutive_failures = 0
                row.transfer_reason = ""
                self._db.commit()
            if row.mode == "human":
                if row.status == "human_active":
                    row.last_customer_message_id = message_id
                    self._db.commit()
                    return {
                        "handled": False,
                        "reason": "human_mode",
                        **self.public_state(conversation_id),
                    }
                # Old automatic handoffs are eligible for AI on the next request.
                row.mode = "ai"
                row.status = "ai_active"
                row.consecutive_failures = 0
                self._db.commit()

            from app.application.client_product_issue_intake import (
                TICKET_AUTH_REQUIRED,
                reply_to_ticket_status_request,
            )
            from app.application.im_app_service import ImApplicationService

            text = body.strip()
            owner = self._db.get(User, customer_user_id)
            cs_id = ImApplicationService(self._db).enterprise_cs_user_id()
            if cs_id is None:
                return {"handled": False, "reason": "channel_unavailable"}
            ticket_reply = await reply_to_ticket_status_request(
                text,
                market_user_id=int(getattr(owner, "market_user_id", 0) or 0),
                market_token=market_token,
                history=lambda: [
                    m for m in self._transcript(conversation_id, cs_id) if m["id"] < message_id
                ],
            )
            if (
                ticket_reply == TICKET_AUTH_REQUIRED
                and defer_missing_credential
                and owner
                and owner.market_user_id
            ):
                return self._wait_for_customer_session(row)
            if ticket_reply is not None:
                return self._finish(row, message_id, ticket_reply, action="ticket_status")
            return None

        async def answer():
            return await self._answer(row, message_id, body.strip())

        if not company_platform_host() or not _enabled() or row.status == "human_active":
            # Keep explicit customer ticket requests available during manual takeover,
            # without invoking a platform employee on the operator's behalf.
            for operation in (intake, status, answer):
                result = await operation()
                if result is not None:
                    return result
            raise RuntimeError("客服未返回处理结果")

        turn = SupportTurn(intake, status, answer)
        try:
            result = await serve_customer_turn(turn)
        except RECOVERABLE_ERRORS:
            logger.warning("Customer support employee could not complete the turn")
            _audit(
                actor=EMPLOYEE_MOD_ID,
                action="enterprise_cs.employee_failed",
                payload={
                    "conversation_id": conversation_id,
                    "customer_message_id": message_id,
                },
            )
            if turn.result is not None:
                return turn.result
            # Never retry an uncertain intake as a new write.
            self._db.rollback()
            self._db.refresh(row)
            if row.status in {"ai_intake_pending", "ai_intake_waiting_session"}:
                return {"handled": False, "reason": "intake_readback_pending"}
            return self._retry(row, message_id)
        _audit(
            actor=EMPLOYEE_MOD_ID,
            action="enterprise_cs.employee_turn",
            payload={
                "conversation_id": conversation_id,
                "customer_message_id": message_id,
                "tool": turn.completed_by,
                "outcome": result.get("action") or result.get("reason"),
            },
        )
        return result

    async def _answer(
        self, row: ImCustomerServiceAutomationState, message_id: int, text: str
    ) -> dict[str, Any]:
        from app.application.client_product_issue_intake import needs_fault_details
        from app.application.im_app_service import ImApplicationService

        conversation_id = row.conversation_id
        cs_id = ImApplicationService(self._db).enterprise_cs_user_id()
        if cs_id is None:
            return {"handled": False, "reason": "channel_unavailable"}
        reason = ""
        if not _enabled():
            reason = "当前未开启自动接待"
        elif any(phrase in text for phrase in _TRANSFER_PHRASES) and not any(
            phrase in text for phrase in _TRANSFER_NEGATIONS
        ):
            reason = "当前会话由自动客服处理。你可以描述具体问题，或提供工单号查询进度"
        elif any(phrase in text for phrase in _HIGH_RISK_PHRASES):
            reason = "会话中无法办理该事项，请在对应业务页面查看可办理的服务"
        if reason:
            return self._finish(row, message_id, reason + "。", action="unresolved", reason=reason)

        from app.application.market_account import _market_internal_api_key
        from app.infrastructure.llm.client import has_request_llm_client

        bridge = not has_request_llm_client() and bool(_market_internal_api_key())
        if not bridge and needs_fault_details(text):
            return self._finish(
                row,
                message_id,
                "您在哪个页面点了什么，之后出现了什么情况？有报错的话，把原文发给我就行。",
                action="clarify",
            )

        try:
            async with asyncio.timeout(45):
                history = [
                    item
                    for item in self._transcript(conversation_id, cs_id)
                    if item["id"] <= message_id
                ]
                self._db.commit()
                draft = await draft_support_reply(
                    turn_id=f"im:{conversation_id}:{message_id}",
                    text=text,
                    history=history,
                    evidence=await retrieve_product_knowledge(text),
                    bridge=bridge,
                )
        except _COMPLETION_ERRORS as error:
            failure: dict[str, Any] = {"reason": "completion_failed"}
            if isinstance(error, EmployeeReviewFailed):
                failure.update(reason="employee_review_failed", employee_id=EMPLOYEE_MOD_ID)
            if isinstance(error, httpx.HTTPStatusError):
                failure["status_code"] = error.response.status_code
                if "Unsupported model " in error.response.text:
                    failure["reason"] = "unsupported_model"
            _audit(
                actor="enterprise-cs-ai",
                action="enterprise_cs.ai_failed",
                payload={
                    "conversation_id": conversation_id,
                    "customer_message_id": message_id,
                    **failure,
                },
            )
            logger.warning("Enterprise CS response attempt failed: %s", type(error).__name__)
            return self._retry(row, message_id)

        return self._finish(
            row,
            message_id,
            draft.text,
            action=draft.action,
            summary=draft.summary,
            reason="资料不足或当前会话无法办理" if draft.action == "unresolved" else "",
            reviewed_sources=draft.reviewed_sources,
        )


_CS_LOCK_NAMESPACE = 28414672
# Lock only a single conversation, rather than every fourth customer.
# Counts include waiters and are removed when the final turn exits.
_turn_locks: dict[int, asyncio.Lock] = {}
_turn_pending: dict[int, int] = {}
_customer_pending: dict[int, int] = {}
_MAX_CONVERSATION_PENDING = 4
_MAX_CUSTOMER_PENDING = 6
_turn_capacity = asyncio.BoundedSemaphore(8)


@contextmanager
def _turn_session(conversation_id: int):
    engine = get_host_engine()
    if engine.dialect.name != "postgresql":
        with HostSessionLocal() as db:
            yield db
        return
    # A session-level lock survives commit and is released if the worker dies.
    with engine.connect() as connection:
        keys = {"namespace": _CS_LOCK_NAMESPACE, "conversation": conversation_id}
        claimed = connection.scalar(
            text("SELECT pg_try_advisory_lock(:namespace, :conversation)"), keys
        )
        connection.commit()
        try:
            if not claimed:
                yield None
            else:
                with Session(bind=connection, autoflush=False) as db:
                    yield db
        finally:
            if claimed and not connection.invalidated:
                connection.rollback()
                connection.execute(
                    text("SELECT pg_advisory_unlock(:namespace, :conversation)"), keys
                )
                connection.commit()


async def process_enterprise_cs_customer_message(
    conversation_id: int,
    customer_user_id: int,
    message_id: int,
    body: str,
    *,
    market_token: str = "",
    defer_missing_credential: bool = False,
):
    # Reject excessive queued work before allocating further model calls. The
    # IM row remains durable and can be recovered after capacity is released.
    if (
        _turn_pending.get(conversation_id, 0) >= _MAX_CONVERSATION_PENDING
        or _customer_pending.get(customer_user_id, 0) >= _MAX_CUSTOMER_PENDING
    ):
        return {"handled": False, "reason": "busy"}
    lock = _turn_locks.setdefault(conversation_id, asyncio.Lock())
    _turn_pending[conversation_id] = _turn_pending.get(conversation_id, 0) + 1
    _customer_pending[customer_user_id] = _customer_pending.get(customer_user_id, 0) + 1
    admitted = False
    try:
        async with lock:
            if _turn_capacity.locked():
                return {"handled": False, "reason": "busy"}
            await _turn_capacity.acquire()
            admitted = True
            with _turn_session(conversation_id) as db:
                if db is None:
                    return {"handled": False, "reason": "busy"}
                row = db.get(ImCustomerServiceAutomationState, conversation_id)
                watermark = row.last_customer_message_id if row else 0
                if message_id > watermark:
                    oldest = db.scalar(
                        select(func.min(ImMessage.id)).where(
                            ImMessage.conversation_id == conversation_id,
                            ImMessage.origin == "customer",
                            ImMessage.id > watermark,
                        )
                    )
                    if oldest is not None and oldest != message_id:
                        return {"handled": False, "reason": "earlier_message_pending"}
                    if (
                        row
                        and row.status == "ai_retrying"
                        and (
                            row.updated_at
                            > utc_now_naive() - timedelta(seconds=RETRY_DELAY_SECONDS)
                        )
                    ):
                        return {"handled": False, "reason": "retry_scheduled"}
                return await EnterpriseCsAutomationService(db).handle_customer_message(
                    conversation_id=conversation_id,
                    customer_user_id=customer_user_id,
                    message_id=message_id,
                    body=body,
                    market_token=market_token,
                    defer_missing_credential=defer_missing_credential,
                )
    finally:
        if admitted:
            _turn_capacity.release()
        pending = _turn_pending[conversation_id] - 1
        if pending:
            _turn_pending[conversation_id] = pending
        else:
            _turn_pending.pop(conversation_id, None)
            _turn_locks.pop(conversation_id, None)
        customer_pending = _customer_pending[customer_user_id] - 1
        if customer_pending:
            _customer_pending[customer_user_id] = customer_pending
        else:
            _customer_pending.pop(customer_user_id, None)
