"""Confirm an exact, privately invited cooperation draft and stage the original owner IM notice.

Only same-company authenticated participants are supported. This is an internal
non-binding intent receipt, never authorization to sign, pay or transfer assets.
"""

from __future__ import annotations

import re
from copy import deepcopy
from io import BytesIO
from typing import Any

from sqlalchemy import select

from app.application.admin_control.solution_reception import PARTNER, checked_cooperation_output
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest


def invitation_text(version: dict, paragraphs: list[str]) -> str:
    return (
        "请确认以下非绑定合作意向草案（不代表签约或付款）：\n"
        + "\n".join(paragraphs)
        + "\n请复制以下整行回复确认：\n"
        + confirmation_text(version)
    )


def confirmation_text(version: dict) -> str:
    return (
        "确认此版本为非绑定合作意向，不代表签约或付款。草案版本："
        f"{version['run_id']}/{version['artifact_id']}/{version['sha256']}"
    )


_CONFIRMATION = re.compile(
    r"确认此版本为非绑定合作意向，不代表签约或付款。草案版本："
    r"(?P<run_id>[A-Za-z0-9_-]{1,160})/(?P<artifact_id>docx_[a-f0-9]{32})/(?P<sha256>[a-f0-9]{64})"
)


def consume_authenticated_im_confirmation(
    conversation_id: int, sender_id: int, persisted_message: dict
) -> dict | None:
    """Called only by the original authenticated personal IM submission routes.

    Ordinary chat is untouched. A version-bearing affirmative message alone is
    insufficient: the original owner must have sent the exact draft invitation
    to this currently authorized participant in this very conversation.
    """
    if not isinstance(persisted_message, dict):
        return None
    text = persisted_message.get("body")
    match = _CONFIRMATION.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return None
    pending = {"status": "awaiting_authorized_confirmation"}
    version = match.groupdict()
    if (
        persisted_message.get("sender_user_id") != sender_id
        or persisted_message.get("conversation_id") != conversation_id
        or persisted_message.get("origin") != "user"
        or type(persisted_message.get("id")) is not int
    ):
        return pending

    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.agent import AgentRunRecord
    from app.db.models.im import ImConversation, ImConversationMember, ImMessage
    from app.db.models.user import User
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    repo = get_agent_run_repository()
    if not isinstance(repo, SQLAlchemyAgentRunRepository):
        return pending
    message_id = persisted_message["id"]
    try:
        with repo.transaction(read_only=True) as db:
            confirmation = db.get(ImMessage, message_id)
            if (
                confirmation is None
                or confirmation.sender_user_id != sender_id
                or confirmation.conversation_id != conversation_id
                or confirmation.body != text
            ):
                return pending
            row = db.get(AgentRunRecord, version["run_id"])
            draft = repo._record_to_run(row) if row else None
            if draft is None:
                return pending
            parent_id = (draft.metadata.get("runtime_context") or {}).get("parent_run_id")
            row = db.get(AgentRunRecord, parent_id) if parent_id else None
            parent = repo._record_to_run(row) if row else None
            if parent is None or not parent.user_id.isdigit() or int(parent.user_id) == sender_id:
                return pending
            tenant = tenant_id_of_run(parent)
            partner = db.get(User, sender_id)
            conv = db.get(ImConversation, conversation_id)
            members = set(
                db.scalars(
                    select(ImConversationMember.user_id).where(
                        ImConversationMember.conversation_id == conversation_id
                    )
                )
            )
            owner_id = int(parent.user_id)
            if (
                not tenant
                or partner is None
                or not partner.is_active
                or str(partner.tenant_id or "") != tenant
                or not conv
                or not conv.is_direct
                or members != {owner_id, sender_id}
            ):
                return pending
            invitations = list(
                db.scalars(
                    select(ImMessage)
                    .where(
                        ImMessage.conversation_id == conversation_id,
                        ImMessage.sender_user_id == owner_id,
                        ImMessage.origin == "user",
                        ImMessage.id < message_id,
                        ImMessage.body.endswith(
                            "\n请复制以下整行回复确认：\n" + text, autoescape=True
                        ),
                    )
                    .order_by(ImMessage.id.desc())
                    .limit(2)
                )
            )
            if len(invitations) != 1:
                return pending
            invitation_id = invitations[0].id
            context = deepcopy(parent.metadata["runtime_context"])
        result = notify_confirmed_intent(
            repo,
            parent_id,
            version,
            invitation_id=invitation_id,
            confirmation_id=message_id,
            context=context,
        )
        return {"status": result["status"]}
    except (PermissionError, ValueError, XiaoxBindingError, *RECOVERABLE_ERRORS):
        return pending


def notify_confirmed_intent(
    repository: Any,
    parent_run_id: str,
    version: dict,
    *,
    invitation_id: int,
    confirmation_id: int,
    context: dict,
) -> dict:
    """Reuse the original owned draft, actual IM messages and atomic receipt notice.

    This host-only consumer does not grant an external account file access, read
    foreign business data, trust a model's statement of agreement or send on a
    third-party channel. The caller must already hold the original owner binding.
    """
    from docx import Document

    from app.application.agent_orchestrator.artifact_files import read_owned_run_file
    from app.application.agent_orchestrator.result_verification import verified_effect_receipt
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.application.employee_runtime.scheduler_failure_notice import (
        _begin_notice_write,
        _publish,
    )
    from app.application.im_app_service import ImApplicationService
    from app.db.models.agent import AgentRunRecord
    from app.db.models.im import ImConversation, ImConversationMember, ImMessage
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.infrastructure.auth.agent_mod_scope import _bound_actor, employee_admin
    from app.infrastructure.xiaox.queue_feedback import _validate_feedback_version
    from app.infrastructure.xiaox.receipts import intermediate_artifact_records

    _validate_feedback_version(version)
    if (
        not isinstance(repository, SQLAlchemyAgentRunRepository)
        or type(invitation_id) is not int
        or type(confirmation_id) is not int
        or not 0 < invitation_id < confirmation_id
    ):
        raise PermissionError("必须绑定原SQL任务及两条有序确认消息")
    with repository.transaction() as db:
        _begin_notice_write(db)

        def read(run_id):
            row = db.get(AgentRunRecord, run_id)
            return repository._record_to_run(row) if row else None

        row = db.get(AgentRunRecord, parent_run_id, with_for_update={"nowait": True})
        parent = repository._record_to_run(row) if row else None
        if (
            parent is None
            or parent.intent != "xiaox.runtime"
            or parent.status not in ("running", "waiting_user", "completed")
        ):
            raise PermissionError("原合作任务不可用")
        original = parent.metadata.get("runtime_context") or {}
        tenant = tenant_id_of_run(parent)
        if (
            not tenant
            or original.get("parent_run_id")
            or original.get("_mod_authorization")
            or original.get("_actor_authorization") != context.get("_actor_authorization")
        ):
            raise PermissionError("原公司Owner任务与当前授权不符")
        session_id = (context.get("_actor_authorization") or {}).get("session_row_id")
        if type(session_id) is not int or not db.get(UserSession, session_id, with_for_update=True):
            raise PermissionError("原公司Owner登录已失效")
        owner = _bound_actor(context, session=db)
        svc = ImApplicationService(db)
        if (
            str(owner.id) != parent.user_id
            or str(owner.tenant_id or "") != tenant
            or not employee_admin(context, owner)
            or svc.get_employee_owner(PARTNER) != owner.id
        ):
            raise PermissionError("缺少同一已登记的生态合作经理Owner")
        key = parent.metadata.get("runtime_current_request_key")
        if not key:
            raise PermissionError("原草稿请求不可用")
        drafts = list(
            intermediate_artifact_records(parent, read, drafts=True, source_key=key, locked_db=db)
        )
        latest = max((item[0]["version"] for item in drafts), default=0)
        eligible = [
            (item, child, art)
            for item, child, art in drafts
            if item["version"] == latest
            and {
                "run_id": item["run_id"],
                "artifact_id": item["artifact_id"],
                "sha256": item["metadata"]["sha256"],
            }
            == version
        ]
        if len(eligible) != 1 or sum(item[0]["version"] == latest for item in drafts) != 1:
            raise PermissionError("只有原任务当前唯一草案版本可确认")
        _, doc_child, artifact = eligible[0]
        doc = Document(BytesIO(read_owned_run_file(doc_child, artifact)))
        paragraphs = [p.text for p in doc.paragraphs]
        related = []
        for call in (parent.metadata.get("xiaox_runtime") or {}).get("calls", {}).values():
            if (call.get("tool_id"), call.get("action")) != ("employee", "execute"):
                continue
            receipt = call.get("receipt") or {}
            child = read(call.get("child_run_id")) if call.get("child_run_id") else None
            if (
                not child
                or child.status != "completed"
                or child.user_id != parent.user_id
                or tenant_id_of_run(child) != tenant
                or (child.metadata.get("runtime_context") or {}).get("parent_run_id")
                != parent.run_id
                or receipt.get("verified") is not True
                or len(child.steps) != 1
                or len(child.tool_calls) != 1
            ):
                continue
            step, action = child.steps[0], child.tool_calls[0]
            if (
                step.params != call.get("params")
                or not verified_effect_receipt(child, step)
                or str(doc_child.steps[0].params.get("user_request"))
                != f"合作意向草案（原员工回执：{child.run_id}）"
            ):
                continue
            fact = checked_cooperation_output(step.params, action.output)
            if fact:
                related.append(fact)
        if len(related) != 1:
            raise PermissionError("草稿缺少同一原任务已完成的唯一生态合作回执")
        invite = db.get(ImMessage, invitation_id, with_for_update=True)
        answer = db.get(ImMessage, confirmation_id, with_for_update=True)
        intended = invitation_text(version, paragraphs)
        if (
            len(intended) > 4000
            or invite is None
            or answer is None
            or invite.conversation_id != answer.conversation_id
            or invite.sender_user_id != owner.id
            or answer.sender_user_id == owner.id
            or invite.origin != "user"
            or answer.origin != "user"
            or invite.operator_user_id is not None
            or answer.operator_user_id is not None
            or invite.body != intended
            or answer.body != confirmation_text(version)
            or not invite.created_at
            or not answer.created_at
            or invite.created_at > answer.created_at
        ):
            raise PermissionError("须由Owner真实邀请、对方逐版本明确确认")
        partner = db.get(User, answer.sender_user_id, with_for_update=True)
        convo = db.get(ImConversation, invite.conversation_id, with_for_update=True)
        members = set(
            db.scalars(
                select(ImConversationMember.user_id).where(
                    ImConversationMember.conversation_id == invite.conversation_id
                )
            )
        )
        if (
            partner is None
            or not partner.is_active
            or str(partner.tenant_id or "") != tenant
            or partner.role not in {"user", "admin", "owner", "super_admin"}
            or convo is None
            or not convo.is_direct
            or members != {owner.id, partner.id}
        ):
            raise PermissionError("受邀对方须为同一授权公司的独立真实会话成员")
        digest = canonical_digest(version)
        before = deepcopy(parent)
        notices = parent.metadata.setdefault("cooperation_intent_notices", {})
        if digest in notices:
            if (
                notices[digest].get("invitation_id") == invitation_id
                and notices[digest].get("confirmation_id") == confirmation_id
            ):
                return {"status": "already_notified", "receipt": notices[digest]}
            raise PermissionError("该版本另有原确认，不重复通知")
        if len(notices) >= 32:
            raise PermissionError("原任务确认次数超过范围")
        label = related[0]["model"]
        if label in ("asset_acquisition", "equity_investment"):
            status = "非绑定意向；资产/股权重大事项须由您最终决定。"
        else:
            status = "非绑定意向；当前公司商业授权尚未核实，不能承诺成交。"
        report = svc.stage_employee_notice(
            owner.id,
            PARTNER,
            f"对方已确认合作意向草案版本 {latest}。{status}\n原任务 {parent.run_id}\n草案SHA-256：{version['sha256']}",
        )
        marker = {
            "invitation_id": invitation_id,
            "confirmation_id": confirmation_id,
            "version": dict(version),
            "notice_message_id": report["message"]["id"],
            "binding_offer": False,
        }
        notices[digest] = marker
        parent.add_event(
            "cooperation.intent.confirmed",
            data={
                "version": dict(version),
                "notice_message_id": marker["notice_message_id"],
                "binding_offer": False,
            },
        )
        if not repository.save_if_unchanged_in_session(
            db, parent, before, require_uncontrolled=True
        ):
            raise PermissionError("原任务已变化或停止，未通知")
    _publish(report)
    return {"status": "notified", "receipt": marker}
