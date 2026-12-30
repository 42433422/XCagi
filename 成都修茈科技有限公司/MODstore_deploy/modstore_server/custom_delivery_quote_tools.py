"""Private-delivery quote tools on the authenticated market XiaoX Butler path."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from modstore_server.customer_delivery_quote_policy import load_company_quote_policy
from modstore_server.customer_service_api_helpers import visible_ticket_or_404
from modstore_server.customer_service_delivery_models import (
    CustomDeliveryQuoteProposalBody,
    custom_delivery_crm,
    custom_delivery_evidence,
    custom_delivery_pricing_mode,
)

QUOTE_READ = "read_custom_delivery_quote"
QUOTE_PROPOSE = "propose_custom_delivery_quote"
QUOTE_TOOLS = frozenset((QUOTE_READ, QUOTE_PROPOSE))


class QuoteLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: int = Field(gt=0, strict=True)


class QuoteProposal(QuoteLookup, CustomDeliveryQuoteProposalBody):
    pass


def _authorized(user: Any) -> bool:
    if (
        getattr(user, "is_admin", False) is not True
        or getattr(user, "deleted_at", None) is not None
    ):
        return False
    try:
        policy = load_company_quote_policy()
    except ValueError:
        return False
    return user.id in policy["authorized_market_admin_ids"]


def quote_tools_for_user(user: Any) -> list[dict[str, Any]]:
    if not _authorized(user):
        return []
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": model.model_json_schema(),
            },
        }
        for name, model, description in (
            (
                QUOTE_READ,
                QuoteLookup,
                "按原定制工单编号查看需求、验收范围及当前客户报价/还价状态。"
                "仅公司授权管理账号；不返回内部成本和利润底线。收到报价后客户自行确认。",
            ),
            (
                QUOTE_PROPOSE,
                QuoteProposal,
                "在公司既有授权成本、利润、折扣和工作量限制内保存本工单报价单。"
                "先读取真实工单和报价版本。工作量为实施估算，不可伪造。超范围停止并交负责人；"
                "本工具不确认客户接受、不创建支付，不发送外部消息。客户只确认当前版本。",
            ),
        )
    ]


def _public_quote(quote: dict[str, Any]) -> dict[str, Any]:
    return {
        key: quote[key]
        for key in (
            "status",
            "quote_no",
            "amount",
            "currency",
            "valid_until",
            "revision",
            "terms_sha256",
            "note",
            "customer_decision",
            "counter_amount",
        )
        if key in quote
    }


async def quote_tool_receipt(
    user: Any,
    db: Any,
    name: str,
    args: Any,
    *,
    request_id: str,
    index: int,
) -> dict[str, Any]:
    from modstore_server.models import User, get_session_factory
    from modstore_server.xiaoc_life_chat import require_admin_life_capability

    receipt = {
        "request_id": f"admin-quote:{request_id}:{index}" if request_id else "",
        "success": False,
        "execution_state": "rejected",
    }
    try:
        require_admin_life_capability(user, 2)
        if not _authorized(user) or db is None or name not in QUOTE_TOOLS:
            raise HTTPException(403, "当前账号未获公司定制报价授权")
        if name == QUOTE_PROPOSE and not request_id:
            raise HTTPException(422, "报价需要原始请求标识")
        parsed = (QuoteProposal if name == QUOTE_PROPOSE else QuoteLookup).model_validate(args)
        # Keep authoritative quote commits separate from the caller's model
        # billing/conversation transaction; resolve the current market identity.
        with get_session_factory()() as quote_db:
            actor = quote_db.get(User, int(user.id))
            if actor is None or not _authorized(actor):
                raise HTTPException(403, "当前账号报价授权已失效")
            ticket = visible_ticket_or_404(quote_db, actor, parsed.ticket_id)
            evidence = custom_delivery_evidence(ticket)
            if (
                ticket.intent != "custom_delivery"
                or custom_delivery_pricing_mode(evidence) != "post_delivery_addon"
            ):
                raise HTTPException(409, "本工单不适用独立定制报价")
            if name == QUOTE_PROPOSE:
                from modstore_server.customer_service_delivery_crm_api import (
                    propose_custom_delivery_quote,
                )

                body = CustomDeliveryQuoteProposalBody.model_validate(
                    parsed.model_dump(exclude={"ticket_id"})
                )
                await propose_custom_delivery_quote(parsed.ticket_id, body, quote_db, actor)
                # Return only the persisted original ticket quote, not the model draft.
                quote_db.refresh(ticket)
                evidence = custom_delivery_evidence(ticket)
            quote = custom_delivery_crm(evidence)["quote"]
            return {
                **receipt,
                "success": True,
                "execution_state": "completed",
                "ticket_id": int(ticket.id),
                "ticket_no": ticket.ticket_no,
                "title": ticket.title,
                "requirements": evidence.get("requirements", ""),
                "acceptance_criteria": evidence.get("acceptance_criteria", ""),
                "quote": _public_quote(quote),
                "expected_revision": quote.get("revision", 0),
                "message": "报价已保存待客户确认" if name == QUOTE_PROPOSE else "已读取原报价",
            }
    except ValidationError:
        return {**receipt, "status_code": 422, "message": "报价工具参数无效"}
    except HTTPException as exc:
        return {**receipt, "status_code": exc.status_code, "message": str(exc.detail)}

    except SQLAlchemyError:
        return {
            **receipt,
            "execution_state": "unknown",
            "retryable": False,
            "message": "报价回执待核对，请读取原工单版本，不重复提交。",
        }
