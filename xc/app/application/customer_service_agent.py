"""Customer-service subagent. A channel owns identity, delivery and ticket writes."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from app.domain.shared_services.kellai_copilot_llm import content_from_completion
from app.domain.shared_services.user_cs_employee_runner import (
    EMPLOYEE_MOD_ID,
    draft_customer_reply_with_employee,
    run_user_cs_employee,
)
from app.node_role import company_platform_host

if TYPE_CHECKING:
    from app.infrastructure.rag.citation_tracker import CitationTracker


@dataclass(frozen=True)
class SupportDraft:
    action: Literal["reply", "clarify", "unresolved"]
    text: str
    summary: str
    reviewed_sources: int = 0


class EmployeeReviewFailed(Exception):
    """No trustworthy review for this exact incoming message."""


async def _review_sources(turn_id: str, text: str, sources: list[str]) -> None:
    result = await run_user_cs_employee(
        {
            "action": "audit_ticket_grounding",
            "ticket": {"id": turn_id, "issue": text, "knowledge_sources": sources},
        }
    )
    review = result.get("data")
    if not (
        result.get("success") is True
        and isinstance(review, dict)
        and review.get("ok") is True
        and review.get("status") == "approved"
        and review.get("ticket_id") == turn_id
        and review.get("ready_for_response_draft") is True
        and review.get("grounded_source_count") == len(sources)
        and review.get("read_only") is True
        and review.get("side_effects") == []
    ):
        raise EmployeeReviewFailed(EMPLOYEE_MOD_ID)


async def draft_support_reply(
    *,
    turn_id: str,
    text: str,
    history: list[dict[str, Any]],
    evidence: CitationTracker,
    bridge: bool,
) -> SupportDraft:
    """Draft one response without a customer credential, database session or send tool."""
    from app.infrastructure.rag.enterprise_cs_knowledge import cite_product_reply

    async def _employee_llm(system_prompt: str, user_prompt: str) -> str:
        if bridge:
            from app.application.market_account import _market_internal_api_key, _proxy_json

            completion = await _proxy_json(
                "POST",
                "/api/internal/cs-intake/enterprise-reply",
                extra_headers={"X-Internal-Api-Key": _market_internal_api_key()},
                json_body={"prompt": user_prompt, "system_prompt": system_prompt},
                sensitive=True,
                retries=1,
                timeout=38,
            )
            return str(completion.get("content") or content_from_completion(completion))

        from app.infrastructure.llm.invoke import chat_completion_openai_format

        completion = await chat_completion_openai_format(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=700,
            profile="customer_copilot",
            reasoning_enabled=False,
        )
        return content_from_completion(completion)

    parsed = await draft_customer_reply_with_employee(
        text=text,
        history=history,
        knowledge_prompt=evidence.format_for_prompt(),
        llm=_employee_llm,
    )
    if not parsed:
        raise ValueError("empty customer service completion")
    action = parsed.get("action")
    reply = str(parsed.get("reply") or "").strip()[:3500]
    summary = str(parsed.get("summary") or "")
    try:
        confidence = float(parsed.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    if (
        parsed.get("risk_level") in {"low", "medium"}
        and math.isfinite(confidence)
        and confidence >= 0.72
    ):
        if action == "reply" and reply:
            cited = cite_product_reply(reply, evidence)
            if cited:
                reviewed = 0
                if company_platform_host():
                    _, citations = evidence.attach_citations(reply)
                    sources = list(dict.fromkeys(c.source_url for c in citations))
                    await _review_sources(turn_id, text, sources)
                    reviewed = len(sources)
                return SupportDraft("reply", cited, summary, reviewed)
        if action == "clarify" and reply:
            return SupportDraft("clarify", reply, summary)
    if (
        action in ("reply", "clarify")
        and parsed.get("risk_level") == "low"
        and math.isfinite(confidence)
        and confidence >= 0.5
        and reply
        and len(reply) <= 160
        and re.match(r"^(?:你好|您好|哈喽|嗨|hi\b|hello\b|在的|我在)", reply, re.I)
        and not any(ch.isdigit() for ch in reply)
        and not any(
            word in reply
            for word in ("保证", "承诺", "退款", "到账", "赔偿", "免费", "密码", "验证码", "%", "￥", "¥")
        )
        and "://" not in reply
        and "www." not in reply.lower()
    ):
        return SupportDraft("clarify", reply, summary)
    return SupportDraft(
        "unresolved",
        "暂时没查到可靠答案。要报修，请发“提交工单：”加上出错页面、操作和报错原文。已有工单可发编号查进度。",
        summary,
    )
