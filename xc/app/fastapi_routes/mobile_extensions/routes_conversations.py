"""Conversation state mobile routes (strangler extract)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Request

from app.fastapi_routes.mobile_api import get_mobile_user
from app.fastapi_routes.mobile_extensions import mobile_error
from app.infrastructure.auth.conversation_scope import verified_conversation_identity
from app.utils.device_system.mobile_api import format_mobile_response
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.application.conversation_state_service import ConversationStateService

logger = logging.getLogger(__name__)
router: APIRouter = APIRouter()

# ── 会话状态管理（非群聊的个人 AI 会话） ──


def _conversation_state_uid(user: Any) -> int:
    uid = int(getattr(user, "id", 0) or 0)
    return uid if uid > 0 else 0


def _state_service(request: Request, user: Any):
    from app.application.conversation_state_service import ConversationStateService

    _, scope = verified_conversation_identity(request, user)
    return ConversationStateService(
        tenant_id=scope.get("tenant_id") or "", mod_id=scope.get("mod_id") or ""
    )


def _conversation_state(
    request: Request,
    user: Any,
    operation: str,
    call: Callable[[ConversationStateService, int], object],
):
    uid = _conversation_state_uid(user)
    if uid <= 0:
        return mobile_error("未授权", 401)
    try:
        return format_mobile_response(data=call(_state_service(request, user), uid))
    except RECOVERABLE_ERRORS:
        logger.exception(operation)
        return mobile_error("会话操作失败", 500)


@router.get("/conversations/states")
async def mobile_conversation_states(request: Request, user=Depends(get_mobile_user)):
    return _conversation_state(
        request, user, "mobile_conversation_states",
        lambda service, uid: service.get_all_states(user_id=uid),
    )


@router.put("/conversations/{conversation_id}/pin")
async def mobile_conversation_toggle_pin(
    conversation_id: str, request: Request, user=Depends(get_mobile_user)
):
    return _conversation_state(
        request, user, "mobile_conversation_toggle_pin",
        lambda service, uid: service.toggle_pinned(user_id=uid, conversation_id=conversation_id),
    )


@router.post("/conversations/{conversation_id}/mark-unread")
async def mobile_conversation_mark_unread(
    conversation_id: str, request: Request, user=Depends(get_mobile_user)
):
    return _conversation_state(
        request, user, "mobile_conversation_mark_unread",
        lambda service, uid: service.mark_unread(user_id=uid, conversation_id=conversation_id),
    )


@router.post("/conversations/{conversation_id}/mark-read")
async def mobile_conversation_mark_read(
    conversation_id: str, request: Request, user=Depends(get_mobile_user)
):
    return _conversation_state(
        request, user, "mobile_conversation_mark_read",
        lambda service, uid: service.mark_read(user_id=uid, conversation_id=conversation_id),
    )


@router.put("/conversations/{conversation_id}/followed")
async def mobile_conversation_toggle_followed(
    conversation_id: str, request: Request, user=Depends(get_mobile_user)
):
    return _conversation_state(
        request, user, "mobile_conversation_toggle_followed",
        lambda service, uid: service.toggle_followed(user_id=uid, conversation_id=conversation_id),
    )


@router.put("/conversations/{conversation_id}/hidden")
async def mobile_conversation_toggle_hidden(
    conversation_id: str, request: Request, user=Depends(get_mobile_user)
):
    return _conversation_state(
        request, user, "mobile_conversation_toggle_hidden",
        lambda service, uid: service.toggle_hidden(user_id=uid, conversation_id=conversation_id),
    )


@router.delete("/conversations/{conversation_id}")
async def mobile_conversation_delete(
    conversation_id: str, request: Request, user=Depends(get_mobile_user)
):
    return _conversation_state(
        request, user, "mobile_conversation_delete",
        lambda service, uid: service.delete(user_id=uid, conversation_id=conversation_id),
    )
