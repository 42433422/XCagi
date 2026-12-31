"""Durable, host-attested origin of a new WeChat customer-service turn.

This is the actual original channel handler's observation, not a fabricated
employee.execute call, a customer ticket or a business-delivery receipt.
No external contact, message body, history, reply body or customer identifier
is stored. The existing AgentRun/SQL task transaction is the sole ledger.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from uuid import UUID

ROLE = "user-customer-service-officer"
INTENT = "support.employee_origin"
PROTOCOL = "host.support-employee-origin.v2"
PUBLIC_INTENTS = frozenset({"consult", "support", "demand"})
# Host-owned projection. No caller/customer text is itself a guide query.

PUBLIC_SUPPORT_QUERIES = MappingProxyType(
    {
        "download": "XCAGI主程序如何下载安装",
        "download_windows": "Windows电脑如何下载XCAGI主程序",
        "download_mac": "Mac电脑如何下载XCAGI主程序",
        "download_mac_arm64": "Mac Apple芯片如何下载XCAGI主程序",
        "download_mac_x64": "Mac Intel芯片如何下载XCAGI主程序",
        "employee_install": "已收到XCAGI定制员工包如何导入安装",
        "employee_visibility": "安装完成但在XCAGI员工目录找不到员工怎么办",
        "first_use": "XCAGI员工安装完成后第一次如何使用",
        "installation_error": "XCAGI软件安装故障如何安全排查",
        "account_login": "XCAGI如何登录企业账号",
        "general": "XCAGI公开安装和使用指引",
    }
)
_BIND_EVENT = "support.origin.public_query_bound"


def _public_query_sha(query: Any) -> str | None:
    if type(query) is not str or query not in PUBLIC_SUPPORT_QUERIES.values():
        return None
    return _canonical(query)


def _canonical(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _scope(context: dict) -> dict | None:
    from app.application.admin_control.duty_dispatch import platform_employee_actor
    from app.infrastructure.auth.agent_mod_scope import validate_actor_context

    actor = context.get("_actor_authorization")
    owner = str(context.get("user_id") or "")
    tenant = str(context.get("tenant_id") or "")
    if (
        not owner
        or not tenant
        or context.get("_local_admin_request") is not True
        or not isinstance(actor, dict)
        or str(actor.get("user_id") or "") != owner
        or str(context.get("actor_id") or owner) != owner
        or any(
            context.get(k)
            for k in ("_mod_authorization", "_credential_authorization", "mod_id", "active_mod_id")
        )
        or validate_actor_context(context) is not None
        or not platform_employee_actor(context, interactive=True)
    ):
        return None
    from app.mod_sdk.product_plane import employee_execution_block_reason

    if employee_execution_block_reason(ROLE, context=context):
        return None
    return {"owner": owner, "tenant": tenant, "authorization_sha256": _canonical(actor)}


def _authorized_request(request: Any, context: dict) -> dict | None:
    from app.application.agent_orchestrator.runtime_context import request_runtime_context
    from app.application.desktop_admin_gate import verified_local_admin
    from app.infrastructure.auth.client_shell_session import client_shell_from_request
    from app.infrastructure.auth.dependencies import session_id_from_request

    if client_shell_from_request(request) != "admin" or not verified_local_admin(
        session_id_from_request(request)
    ):
        return None
    # Bind the context to this exact request again; a different otherwise valid
    # administrator session is not proof of authority for this channel event.
    current = request_runtime_context(request)
    if any(
        current.get(k) != context.get(k)
        for k in (
            "user_id",
            "actor_id",
            "tenant_id",
            "_actor_authorization",
            "_local_admin_request",
        )
    ):
        return None
    return _scope(context)


def _repo():
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    repo = get_agent_run_repository()
    return repo if isinstance(repo, SQLAlchemyAgentRunRepository) else None


@dataclass(frozen=True)
class OriginAdmission:
    state: str
    run_id: str = ""
    correlation_id: str = ""
    # Host process-only original snapshot. Never serialize to renderer/model.
    _snapshot: Any = None


def _descriptor(
    run: Any,
    scope: dict,
    correlation: str,
    raw_query_sha: str | None = None,
    message_sha: str | None = None,
) -> bool:
    meta = run.metadata or {}
    saved = meta.get("support_origin") or {}
    ctx = meta.get("runtime_context") or {}
    raw = saved.get("raw_query_sha256")
    projected = saved.get("public_query_sha256")
    expected = {
        "protocol": PROTOCOL,
        "recipient_employee_id": ROLE,
        "correlation_id": correlation,
        "raw_query_sha256": raw,
        "message_sha256": saved.get("message_sha256"),
        **scope,
    }
    if projected is not None:
        if projected not in {_canonical(q) for q in PUBLIC_SUPPORT_QUERIES.values()}:
            return False
        expected["public_query_sha256"] = projected
    return (
        run.intent == INTENT
        and str(run.user_id) == scope["owner"]
        and bool(re.fullmatch(r"[0-9a-f]{64}", str(saved.get("message_sha256") or "")))
        and (message_sha is None or saved.get("message_sha256") == message_sha)
        and isinstance(raw, str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", raw))
        and (raw_query_sha is None or raw == raw_query_sha)
        and saved == expected
        and str(ctx.get("tenant_id")) == scope["tenant"]
        and ctx.get("employee_id") == ROLE
        and ctx.get("source") == INTENT
        and ctx.get("turn_id") == f"wechat-support-origin-{correlation}"
        and (meta.get("task_context") or {}).get("task_id")
        == f"wechat_support_origin_{correlation}"
        and not run.steps
        and not run.tool_calls
    )


def admit_support_employee_origin(
    request: Any, context: dict, *, received_event: str, message: str
) -> OriginAdmission:
    """Call only in original host bridge after the actual role/target admission."""
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.task_context import apply_task_context

    try:
        event = str(UUID(received_event))
        scope = _authorized_request(request, context)
        query = str(message or "").strip()[:500]
        repo = _repo()
        if not scope or not query or repo is None:
            return OriginAdmission("unavailable")
        correlation = _canonical(
            {
                "source": "wechat_public_support",
                "owner": scope["owner"],
                "tenant": scope["tenant"],
                "event": event,
            }
        )
        query_sha = _canonical(query)
        message_sha = _canonical(str(message or "").strip())
        ctx = {
            "user_id": scope["owner"],
            "tenant_id": scope["tenant"],
            "employee_id": ROLE,
            "source": INTENT,
            "turn_id": f"wechat-support-origin-{correlation}",
            "task_id": f"wechat_support_origin_{correlation}",
        }
        run = AgentRun(
            user_id=scope["owner"],
            message="用户客服接待原事件（仅宿主回执）",
            intent=INTENT,
            status="running",
        )
        run.metadata.update(
            runtime_context=ctx,
            non_retryable=True,
            support_origin={
                "protocol": PROTOCOL,
                "recipient_employee_id": ROLE,
                "correlation_id": correlation,
                "raw_query_sha256": query_sha,
                "message_sha256": message_sha,
                **scope,
            },
        )
        apply_task_context(run, ctx)
        run.add_event("run.created", "原客服接待宿主事件登记")
        saved, created = repo.create_task_run(run)
        if not _descriptor(saved, scope, correlation, query_sha, message_sha):
            return OriginAdmission("conflict", saved.run_id, correlation)
        if not created:
            return OriginAdmission("duplicate", saved.run_id, correlation)
        return OriginAdmission("admitted", saved.run_id, correlation, saved)
    except Exception:  # noqa: BLE001 - fail closed at host evidence boundary
        # Receipt failure must not invent role identity or prevent original
        # unrelated reception; the caller gets explicit unavailable.
        return OriginAdmission("unavailable")


def _is_open(run: Any, scope: dict, correlation: str) -> bool:
    from datetime import UTC, datetime, timedelta

    if (
        run is None
        or run.status != "running"
        or run.error
        or run.metadata.get("non_retryable") is not True
        or run.final_output
        or not _descriptor(run, scope, correlation)
        or sum(e.event_type == "run.created" for e in run.events) != 1
        or any(
            e.event_type not in {"run.created", "run.state_changed", _BIND_EVENT}
            for e in run.events
        )
    ):
        return False
    projected = (run.metadata.get("support_origin") or {}).get("public_query_sha256")
    if sum(e.event_type == _BIND_EVENT for e in run.events) != (1 if projected else 0):
        return False
    now = datetime.now(UTC)
    created = datetime.fromisoformat(run.created_at)
    return now - timedelta(minutes=10) <= created <= now


def bind_current_support_query(
    admission: OriginAdmission, context: dict, query: str
) -> OriginAdmission | None:
    """Bind one exact host-owned public projection to the admitted original.

    Raw message/query digests remain unchanged. The updated CAS snapshot must
    be used for settlement. Repeating the same bound projection is harmless;
    selecting a different one or a stale/unknown/cross-scope event fails closed.
    """
    projected = _public_query_sha(query)
    if projected is None or admission.state != "admitted" or admission._snapshot is None:
        return None
    try:
        scope, repo = _scope(context), _repo()
        previous = admission._snapshot
        original = previous.metadata.get("support_origin") or {}
        if (
            not scope
            or repo is None
            or previous.run_id != admission.run_id
            or not _is_open(previous, scope, admission.correlation_id)
        ):
            return None
        current = repo.get(admission.run_id)
        if not _is_open(current, scope, admission.correlation_id) or not _descriptor(
            current,
            scope,
            admission.correlation_id,
            original.get("raw_query_sha256"),
            original.get("message_sha256"),
        ):
            return None
        current_binding = current.metadata["support_origin"].get("public_query_sha256")
        if current_binding is not None:
            return (
                OriginAdmission("admitted", current.run_id, admission.correlation_id, current)
                if current_binding == projected
                else None
            )
        # Compare against original host snapshot, not an arbitrary refreshed row.
        if original.get("public_query_sha256") is not None:
            return None
        bound = copy.deepcopy(previous)
        bound.metadata["support_origin"]["public_query_sha256"] = projected
        bound.add_event(_BIND_EVENT, "已绑定固定公开问题投影（不含原始客户文字）")
        if not repo.save_if_unchanged(bound, previous, require_uncontrolled=True):
            # A concurrent identical binder may have won; only a read-back of
            # exactly the same original and projection is acceptable.
            winner = repo.get(admission.run_id)
            if (
                not _is_open(winner, scope, admission.correlation_id)
                or not _descriptor(
                    winner,
                    scope,
                    admission.correlation_id,
                    original.get("raw_query_sha256"),
                    original.get("message_sha256"),
                )
                or winner.metadata["support_origin"].get("public_query_sha256") != projected
            ):
                return None
            return OriginAdmission("admitted", winner.run_id, admission.correlation_id, winner)
        return OriginAdmission("admitted", bound.run_id, admission.correlation_id, bound)
    except Exception:  # noqa: BLE001 - fail closed at host evidence boundary
        return None


def settle_support_employee_origin(
    admission: OriginAdmission, context: dict, outcome: dict | None
) -> dict | None:
    """Only the actual host invocation may settle its original admitted snapshot."""
    if admission.state != "admitted" or admission._snapshot is None:
        return None
    try:
        scope, repo = _scope(context), _repo()
        prev = admission._snapshot
        saved = prev.metadata.get("support_origin") or {}
        if (
            not scope
            or repo is None
            or prev.status != "running"
            or not _descriptor(prev, scope, admission.correlation_id, saved.get("raw_query_sha256"))
        ):
            return None
        actual = outcome if isinstance(outcome, dict) else {}
        action = actual.get("action")
        intent = actual.get("intent")
        # This is the observed structured decision of the original configured
        # pack, not a determination that a public guide is actually missing.
        handoff = actual.get("handoff") is True and action == "reply" and intent in PUBLIC_INTENTS
        result = {
            "action": action if action in ("reply", "skip") else "unknown",
            "intent": intent if intent in PUBLIC_INTENTS else "other",
            "handoff": bool(handoff),
        }
        run = copy.deepcopy(prev)
        run.status = "completed" if result["action"] != "unknown" else "failed"
        run.error = "" if result["action"] != "unknown" else "original_origin_result_unknown"
        run.final_output = {
            "support_origin_result": result,
            "message": "原客服当轮处理已记录；不表示对外发送或客户问题解决",
        }
        run.add_event(
            "run.completed" if run.status == "completed" else "run.failed",
            "原客服当轮处理回执（非对外送达）",
        )
        if not repo.save_if_unchanged(run, prev, require_uncontrolled=True):
            return None
        return result
    except Exception:  # noqa: BLE001 - fail closed at host evidence boundary
        return None


def read_verified_support_origin(
    context: dict, *, origin_run_id: str, correlation_id: str, query: str
) -> dict | None:
    """Read-only current-authority check for the original actual handoff."""
    try:
        scope, repo = _scope(context), _repo()
        if not scope or repo is None or not re.fullmatch(r"[0-9a-f]{64}", correlation_id):
            return None
        run = repo.get(origin_run_id)
        query_sha = _public_query_sha(query)
        if (
            query_sha is None
            or run is None
            or run.status != "completed"
            or run.error
            or not _descriptor(run, scope, correlation_id)
            or run.metadata["support_origin"].get("public_query_sha256") != query_sha
            or sum(e.event_type == _BIND_EVENT for e in run.events) != 1
            or sum(e.event_type == "run.created" for e in run.events) != 1
            or sum(e.event_type == "run.completed" for e in run.events) != 1
            or any(e.event_type == "run.failed" for e in run.events)
        ):
            return None
        result = run.final_output.get("support_origin_result")
        if (
            not isinstance(result, dict)
            or set(result) != {"action", "intent", "handoff"}
            or (
                result["action"] != "reply"
                or result["intent"] not in PUBLIC_INTENTS
                or result["handoff"] is not True
            )
        ):
            return None
        return {
            "verified": True,
            "origin_run_id": run.run_id,
            "origin_task_id": run.metadata["task_context"]["task_id"],
            "recipient_employee_id": ROLE,
            "owner": scope["owner"],
            "tenant": scope["tenant"],
            "correlation_id": correlation_id,
            "query_sha256": query_sha,
            "result": dict(result),
        }
    except Exception:  # noqa: BLE001 - fail closed at host evidence boundary
        return None


def read_current_support_origin(
    context: dict, *, origin_run_id: str, correlation_id: str, query: str
) -> dict | None:
    """Read a currently admitted event, not proof that its employee ran or succeeded.

    Used only by the original host's narrowly scoped public-guide gate restore.
    A stale/settled/unknown event grants no current-call access.
    """
    try:
        scope, repo = _scope(context), _repo()
        query_sha = _public_query_sha(query)
        if (
            query_sha is None
            or not scope
            or repo is None
            or not isinstance(correlation_id, str)
            or not re.fullmatch(r"[0-9a-f]{64}", correlation_id)
        ):
            return None
        run = repo.get(origin_run_id)
        if (
            not _is_open(run, scope, correlation_id)
            or run.metadata["support_origin"].get("public_query_sha256") != query_sha
        ):
            return None
        return {
            "state": "running",
            "admitted": True,
            "origin_run_id": run.run_id,
            "origin_task_id": run.metadata["task_context"]["task_id"],
            "recipient_employee_id": ROLE,
            "owner": scope["owner"],
            "tenant": scope["tenant"],
            "correlation_id": correlation_id,
            "query_sha256": query_sha,
        }
    except Exception:  # noqa: BLE001 - fail closed at host evidence boundary
        return None
