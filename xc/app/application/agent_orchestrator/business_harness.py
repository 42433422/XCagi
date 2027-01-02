"""XCAGI Business Harness protocol helpers.

The harness keeps a business conversation (thread), one user turn, one durable
task, one or more execution attempts, approval gates, events, and the terminal
business result as separate identities.  The helpers in this module are pure so
all execution entry points can share the same contract.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from xcagi_core import business_result_receipts

from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, SUCCEEDED_STATES
from app.domain.task_lifecycle.agent_runtime_results import withhold_runtime_output
from app.domain.task_lifecycle.public_step_errors import public_run_error
from app.utils.scalars import coerce_int

BUSINESS_HARNESS_PROTOCOL = "xcagi.business-harness.v1"
TERMINAL_RUN_STATUSES = AGENT_TERMINAL_STATES
ERP_ORDER_TOOL_NAME = "execute_erp_capability"
UNEXECUTED_ORDER_ERROR = "业务动作未执行：没有工具调用或有效写入回执，未确认任何数据变更"
_ORDER_WRITE_RE = re.compile(r"开单|开一张|创建销售订单|新建订单|生成.{0,12}单据")
_ORDER_NEGATED_RE = re.compile(
    r"(?:不要|别|勿|无需|不用).{0,6}(?:开单|开一张|创建销售订单|新建订单|生成单据)"
)

# Negation belongs to the immediately following mutation(s), not the entire
# request. For example, "查询商品，不得创建、修改任何记录" is a read, but
# "创建客户，不要修改现有客户" still needs an original write receipt.
_BUSINESS_MUTATION = r"(?:新增|添加|创建|新建|修改|更新|删除|移除|写入|入库)"
_NEGATED_BUSINESS_MUTATIONS_RE = re.compile(
    r"(?:不允许|不需要|不想再|不想|不可以|不得|不能|不应|不要|不用|不必|不准|"
    r"禁止|请勿|千万别|别再|无需|勿|别|不)"
    r"(?:再|先|马上|立刻|帮我|给我|帮|给|去|来|另行|额外)?\s*"
    + _BUSINESS_MUTATION
    + r"(?:\s*(?:、|以及|和|或|及)\s*"
    + _BUSINESS_MUTATION
    + r")*"
)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any, *, limit: int = 512) -> str:
    return str(value or "").strip()[:limit]


def ensure_business_harness_context(
    context: dict[str, Any] | None,
    *,
    message: str = "",
) -> dict[str, Any]:
    """Return a context with stable turn/task IDs without conflating the thread."""
    normalized = dict(context or {})
    conversation_id = _text(
        normalized.get("conversation_id") or normalized.get("session_id"), limit=160
    )
    turn_id = _text(normalized.get("turn_id"), limit=160) or f"turn_{uuid.uuid4().hex}"
    task_id = _text(normalized.get("task_id"), limit=160) or f"task_{uuid.uuid4().hex}"
    normalized.update(
        {
            "business_harness_protocol": BUSINESS_HARNESS_PROTOCOL,
            "turn_id": turn_id,
            "task_id": task_id,
        }
    )
    if conversation_id:
        normalized["conversation_id"] = conversation_id
        normalized.setdefault("session_id", conversation_id)
    if message and not _text(normalized.get("task_title"), limit=80):
        normalized["task_title"] = _text(message, limit=80)
    return normalized


def harness_event_context(run: Any) -> dict[str, Any]:
    """Build the identity envelope attached to every durable run event."""
    metadata = _mapping(getattr(run, "metadata", None))
    task = _mapping(metadata.get("task_context"))
    runtime = _mapping(metadata.get("runtime_context"))
    return {
        "protocol": BUSINESS_HARNESS_PROTOCOL,
        "task_id": _text(
            task.get("task_id") or runtime.get("task_id") or getattr(run, "run_id", ""), limit=160
        ),
        "turn_id": _text(task.get("turn_id") or runtime.get("turn_id"), limit=160),
        "conversation_id": _text(
            task.get("conversation_id")
            or runtime.get("conversation_id")
            or runtime.get("session_id"),
            limit=160,
        ),
        "run_id": _text(getattr(run, "run_id", ""), limit=96),
        "attempt": max(1, coerce_int(task.get("attempt"))),
    }


def _iter_result_payloads(run: Any) -> list[dict[str, Any]]:
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep

    payloads: list[dict[str, Any]] = []
    final_output = _mapping(getattr(run, "final_output", None))
    node_outputs = final_output.get("node_outputs")
    if isinstance(node_outputs, dict):
        payloads.extend(value for value in node_outputs.values() if isinstance(value, dict))
    for step in getattr(run, "steps", []) or []:
        output = (
            verified_step_output(run, step)
            if isinstance(run, AgentRun) and isinstance(step, AgentStep)
            else getattr(step, "output", {})
        )
        if isinstance(output, dict) and output not in payloads:
            payloads.append(output)
    for key in ("chat_payload", "xiaox_result"):
        if isinstance(value := final_output.get(key), dict):
            payloads.append(value)
    return payloads


def _catalog_summary(run: Any) -> str:
    steps = list(getattr(run, "steps", []) or [])
    if len(steps) != 1 or getattr(steps[0], "tool_id", "") != "catalog_products_v1":
        return ""
    output = getattr(steps[0], "output", {}) or {}
    projected = ((getattr(run, "final_output", {}) or {}).get("node_outputs") or {}).get(
        steps[0].node_id
    )
    if (
        isinstance(projected, dict)
        and projected.get("outcome") == "historical_saved"
        and projected.get("business_action_id") == f"agent:{run.run_id}:{steps[0].step_id}"
        and projected.get("data") == output.get("data")
        and projected.get("business_verification") == output.get("business_verification")
    ):
        output = projected
    if (
        output.get("outcome") == "historical_saved"
        and output.get("success") is False
        and output.get("historical_effect_verified") is True
        and output.get("current_matches") is False
        and output.get("fresh_save") is False
        and not output.get("reconciliation_required")
        and (output.get("business_verification") or {}).get("verified") is True
        and (output.get("business_verification") or {}).get("method") == "catalog_price_receipt_v1"
    ):
        return "原修改已核验，但当前已有后续变更；本次未保存"
    step = steps[0]
    output = getattr(step, "output", {}) or {}
    verification = output.get("business_verification")
    if (
        getattr(run, "status", "") in SUCCEEDED_STATES
        and step.action in {"append_price", "correct_price"}
        and output.get("outcome") == "rejected_no_effect"
        and output.get("operation_outcome") == "rejected_no_effect"
        and output.get("success") is False
        and output.get("historical_effect_verified") is False
        and output.get("current_matches") is False
        and output.get("fresh_save") is False
        and output.get("retryable") is False
        and not output.get("reconciliation_required")
        and output.get("business_action_id") == f"agent:{run.run_id}:{step.step_id}"
        and isinstance(verification, dict)
        and verification.get("verified") is True
        and verification.get("source_binding_verified") is True
        and verification.get("method") == "catalog_price_receipt_v1"
    ):
        return "未保存：审核前态已变化；原操作已核验无副作用"
    return ""


def _result_summary(run: Any, payloads: list[dict[str, Any]]) -> str:
    status = _text(getattr(run, "status", ""), limit=32)
    metadata = getattr(run, "metadata", {}) or {}
    if status in (AGENT_TERMINAL_STATES - SUCCEEDED_STATES) | {"blocked", "paused"} and (
        metadata.get("non_retryable")
        or (metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
    ):
        warning = "任务已停止后续执行；已有调用的结果待核对，请勿重复提交"
        error = public_run_error(run) if status == "failed" else ""
        return f"{error}\n{warning}" if error else warning
    if status == "failed":
        if not getattr(run, "steps", None) and any(
            data.get("action") == "workflow_planning_failed"
            and data.get("execution_started") is False
            for payload in payloads
            if isinstance(data := payload.get("data"), dict)
        ):
            return "计划未通过复核，业务操作未开始"
        return public_run_error(run) or "业务任务执行失败，详细信息已记录"
    if status == "cancelled":
        return "业务任务已取消，未继续执行"
    if status == "timed_out":
        return public_run_error(run) or "业务任务执行超时，原任务与回执已保留，尚未确认完成"
    if status == "rejected":
        return "业务任务已拒绝，未继续执行"
    if status == "blocked":
        return public_run_error(run) or "业务任务已被安全校验阻止，未确认执行完成"
    if status == "paused":
        return "业务任务已暂停，等待处理；尚未确认完成"
    for payload in reversed(payloads):
        raw_nested = payload.get("data")
        nested: dict[str, Any] = raw_nested if isinstance(raw_nested, dict) else {}
        for candidate in (
            payload.get("response"),
            payload.get("message"),
            payload.get("output") if payload.get("runtime") == "xiaox" else None,
            nested.get("message"),
            nested.get("summary"),
        ):
            text = _text(candidate, limit=800)
            if text:
                return text
    return "业务任务已完成"


def _result_facts(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    facts: dict[str, Any] = business_result_receipts(payloads)[0]
    return facts


def order_write_requested(message: str) -> bool:
    """True when the user asked to create an order or a downloadable document."""
    text = str(message or "")
    if _ORDER_NEGATED_RE.search(text):
        return False
    return _ORDER_WRITE_RE.search(text) is not None


def forced_order_tool_choice(message: str, tools: list[Any] | None) -> dict[str, Any] | None:
    """Force the registered ERP tool so an order request cannot end as plain text."""
    if not order_write_requested(message):
        return None
    names = {
        str((tool.get("function") or {}).get("name") or "").strip()
        for tool in tools or []
        if isinstance(tool, dict)
    }
    if ERP_ORDER_TOOL_NAME not in names:
        return None
    return {"type": "function", "function": {"name": ERP_ORDER_TOOL_NAME}}


def business_write_requested(message: str) -> bool:
    from app.domain.conversation.services.chat_tool_intent import looks_like_business_db_write

    # Remove only explicitly prohibited CRUD verbs. Preserve independent
    # positive instructions and the original execution/authorization guards.
    positive_text = _NEGATED_BUSINESS_MUTATIONS_RE.sub("", str(message or ""))
    explicit_mutation = bool(
        re.search(
            _BUSINESS_MUTATION + r"|\b(?:add|create|insert|upsert|update|delete|remove)\b",
            positive_text,
            re.IGNORECASE,
        )
    )
    return order_write_requested(positive_text) or (
        explicit_mutation and looks_like_business_db_write(positive_text)
    )


def mark_unexecuted_order_run(run: Any, message: str) -> bool:
    """Downgrade a text-only mutation without a verified write receipt."""
    if str(getattr(run, "status", "")) not in SUCCEEDED_STATES or not business_write_requested(
        message
    ):
        return False
    calls = list(getattr(run, "tool_calls", []) or [])
    from app.domain.task_lifecycle.results import execution_result_requires_reconciliation

    if any(
        isinstance(getattr(call, "output", None), dict)
        and execution_result_requires_reconciliation(call.output)
        for call in calls
    ):
        return False
    read_only = {
        "read",
        "query",
        "list",
        "get",
        "search",
        "inspect",
        "describe",
        "export",
        "fetch",
        "lookup",
        "view",
        "select",
        "count",
        "preview",
        "download",
        "verify",
    }

    def is_potential_write(call: Any) -> bool:
        action = str(getattr(call, "action", "") or "").strip().lower()
        params = getattr(call, "params", None)
        if action in {"execute", "exec", "run"} and isinstance(params, dict):
            action = str(params.get("action") or action).strip().lower()
        return action not in read_only

    if any(
        is_potential_write(call)
        and str(getattr(call, "status", "") or "").lower() == "completed"
        and not (
            isinstance(getattr(call, "output", None), dict) and call.output.get("success") is False
        )
        for call in calls
    ):
        return False
    order_creation = bool(re.search(r"开单|开一张|创建销售订单|新建订单", str(message or "")))
    if (
        not order_creation
        and order_write_requested(message)
        and list(getattr(run, "artifacts", []) or [])
        and any(
            str(getattr(call, "action", "") or "").lower() == "export"
            and str(getattr(call, "status", "") or "") == "completed"
            for call in calls
        )
    ):
        return False
    if business_result_receipts(_iter_result_payloads(run))[1] is not None:
        return False
    run.status = "failed"
    run.error = UNEXECUTED_ORDER_ERROR
    return True


def guard_unexecuted_payload(run: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Do not expose a model's claimed write as a successful business receipt."""
    if getattr(run, "error", "") != UNEXECUTED_ORDER_ERROR:
        return payload
    data = dict(payload.get("data") or {}) if isinstance(payload.get("data"), dict) else {}
    data.update(text=UNEXECUTED_ORDER_ERROR, action="business_action_not_executed")
    return {
        **payload,
        "success": False,
        "execution_state": "failed",
        "message": UNEXECUTED_ORDER_ERROR,
        "response": UNEXECUTED_ORDER_ERROR,
        "data": data,
    }


def _verified_task_admissions(run: Any) -> list[dict[str, Any]]:
    """Project only host-bound source proofs, not an executor's admission labels."""
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        step_verification_blocked,
    )

    admissions = []
    sources = {
        ("employee", "execute"): ("employee_task_ledger", "business_effect_verified"),
        ("enterprise_cognition", "plan"): ("enterprise_authority", "business_execution_verified"),
        ("excel_import", "office_stage"): ("docking_approval", "business_execution_verified"),
        ("dataset_rag", "rebuild_index"): ("dataset_rebuild_store", "business_effect_verified"),
    }
    for step in getattr(run, "steps", []) or []:
        source = sources.get((step.tool_id, step.action))
        if source is None or step.status != "completed":
            continue
        call = latest_step_call(run, step)
        report = call.metadata.get("verification") if call else None
        if (
            not isinstance(report, dict)
            or report.get("status") != "verified"
            or report.get("accepted") is not True
            or step_verification_blocked(run, step)
        ):
            continue
        for check in report.get("checks", []):
            evidence = check.get("evidence") or {}
            if (
                check.get("source")
                in (
                    {"employee_task_ledger", "canonical_employee_run"}
                    if source[0] == "employee_task_ledger"
                    else {source[0]}
                )
                and check.get("status") == "passed"
                and evidence.get("admission_verified") is True
                and evidence.get(source[1]) is False
                and (
                    source[0] != "employee_task_ledger" or evidence.get("scope") == "task_admission"
                )
            ):
                admissions.append(
                    {
                        "source": check["source"],
                        "scope": "task_admission",
                        "task_id": evidence.get("task_id"),
                        "current_child_status": evidence.get("current_child_status"),
                        "business_effect_verified": False,
                        **(
                            {"approval_request_id": evidence.get("approval_request_id")}
                            if source[0] == "docking_approval"
                            else {}
                        ),
                    }
                )
    return admissions


def direct_chat_reply(run: Any) -> bool:
    """Identify a host-recorded text reply, excluding direct reads and action receipts."""
    if getattr(run, "intent", "") != "chat_reply" or run.metadata.get("trace_mode") != "post_execution":
        return False
    payload = _mapping(run.final_output.get("chat_payload"))
    data = _mapping(payload.get("data"))
    return (
        payload.get("runtime") != "xiaox" and data.get("action") == "chat_reply" and data.get("lane") == "direct"
        and not (run.steps or run.tool_calls or run.artifacts or run.final_output.get("xiaox_result"))
    )


def ensure_terminal_business_result(run: Any) -> dict[str, Any]:
    """Attach a bounded, user-readable terminal result to a completed run."""
    status = _text(getattr(run, "status", ""), limit=32)
    if status not in TERMINAL_RUN_STATUSES:
        return {}
    status = "completed" if status in SUCCEEDED_STATES else status
    final_output = dict(_mapping(getattr(run, "final_output", None)))
    runtime_key = next(
        (key for key in ("xiaox_result", "chat_payload") if _mapping(final_output.get(key)).get("runtime") == "xiaox"),
        None,
    )
    runtime_result = final_output[runtime_key] if runtime_key else {}
    reply_only = bool(runtime_result) and runtime_result.get("business_completed") is not True
    direct = direct_chat_reply(run)
    terminal_catalog = _catalog_summary(run)
    if terminal_catalog:
        status = "failed"  # Workflow completion is not success of a rejected/historical save.
    admissions = _verified_task_admissions(run) if status == "completed" else []
    existing = final_output.get("business_result")
    if (
        not terminal_catalog
        and not runtime_result
        and not admissions
        and isinstance(existing, dict)
        and existing.get("protocol") == BUSINESS_HARNESS_PROTOCOL
        and not (direct and existing.get("status") == "completed")
    ):
        return dict(existing)
    payloads = _iter_result_payloads(run)
    identity = harness_event_context(run)
    artifacts = getattr(run, "artifacts", []) or []
    facts, source = business_result_receipts(payloads)
    if source is not None:
        ids = _mapping(source.get("approval")).get("approval_request_ids")
        approval_ids = [_text(item, limit=96) for item in ids] if isinstance(ids, list) else []
        approval_message = _text(source.get("message")).rstrip()
    else:
        approval_ids = [
            item["approval_request_id"]
            for item in admissions
            if item.get("source") == "docking_approval" and item.get("approval_request_id")
        ]
        approval_message = ""
        if not approval_ids and any(
            item.get("current_child_status") == "waiting_approval" for item in admissions
        ):
            approval_message = "任务已接收，子任务仍待独立审批；业务尚未执行。"
    pending = source is not None or bool(approval_ids or approval_message)
    # 审批门后的业务动作**未执行**：此处报 success=true 正是界面谎称
    # 「智能任务执行完成」的来源。终态以审批事实为准，而非外层对话是否正常结束。
    unexecuted = (
        not reply_only
        and source is None
        and mark_unexecuted_order_run(run, str(getattr(run, "message", "") or ""))
    ) or str(getattr(run, "error", "") or "") == UNEXECUTED_ORDER_ERROR
    if unexecuted:
        status = "failed"
    if runtime_key and runtime_result.get("ok") is True and status != "completed":
        runtime_result = dict(runtime_result)
        withhold_runtime_output(
            runtime_result, status=status, error=public_run_error(run) or "业务结果未通过核验"
        )
        final_output[runtime_key] = runtime_result
    result_status = (
        "pending_approval" if pending else "pending" if admissions and not unexecuted else status
    )
    if pending:
        summary = approval_message or "该业务操作已创建审批请求，审批通过后才会执行"
    elif unexecuted:
        summary = UNEXECUTED_ORDER_ERROR
    elif admissions:
        summary = "任务已登记并通过原账本核验；子任务的业务结果尚未确认。"
    else:
        summary = terminal_catalog or _result_summary(run, payloads)
    if (reply_only or direct) and not pending and status == "completed":
        # Completing a reply or some verified actions cannot prove the user's
        # whole business goal. The reply and business projections stay distinct.
        result_status = "reply_completed"
        summary = ""
        if runtime_result.get("reconciliation_required") or runtime_result.get(
            "requires_reconciliation"
        ):
            result_status = "unknown"
            summary = "已有调用的结果尚待核对，请勿重复提交业务操作"
        elif runtime_result and runtime_result.get("ok", runtime_result.get("success")) is not True:
            result_status = _text(runtime_result.get("execution_state"), limit=32) or "failed"
            if result_status == "completed":
                result_status = "goal_verification_required"
            summary = _text(runtime_result.get("error"), limit=800) or "本次操作未完成，请查看具体错误。"
    linked_module_reads: dict[tuple[str, str], dict[str, Any]] = {}
    for item in payloads:
        item_data = item.get("data")
        if (
            isinstance(item_data, dict)
            and item_data.get("lane") == "direct_read"
            and item_data.get("module_tool")
            and item_data.get("tool_executed") is not False
        ):
            key = (str(item_data.get("module_tool")), str(item_data.get("module_run_id") or ""))
            linked_module_reads[key] = item_data
    completed_tools = sum(
        str(getattr(call, "status", "")) == "completed"
        for call in (getattr(run, "tool_calls", []) or [])
    ) + sum(max(1, int(d.get("completed_tool_count") or 1)) for d in linked_module_reads.values())

    result = {
        "protocol": identity.pop("protocol"),
        "status": result_status,
        "success": result_status == "completed",
        "pending_approval": pending,
        "summary": summary,
        "facts": facts,
        **identity,
        "evidence": {
            "event_count": len(getattr(run, "events", []) or []),
            "completed_tool_count": completed_tools,
            **(
                {
                    "module_tools": sorted({k[0] for k in linked_module_reads}),
                    "module_run_ids": sorted({k[1] for k in linked_module_reads if k[1]}),
                }
                if linked_module_reads else {}
            ),
            "pending_approval": pending,
            **(
                {
                    "scope": "task_admission",
                    "business_effect_verified": False,
                    "admitted_tasks": admissions,
                }
                if admissions
                else {}
            ),
            "approval_request_ids": approval_ids,
            "artifact_ids": [
                aid for artifact in artifacts
                if (aid := _text(getattr(artifact, "artifact_id", ""), limit=96))
            ],
        },
        "projection_key": f"{BUSINESS_HARNESS_PROTOCOL}:{identity['run_id']}:{result_status}",
    }
    if runtime_result or direct:
        result.update(
            business_completed=result["success"]
            and runtime_result.get("business_completed") is True,
            verified_operations=runtime_result.get("verified_operations") is True,
            reply_completed=result_status == "reply_completed",
        )
    final_output["business_result"] = result
    run.final_output = final_output
    return result


_VISIBLE_BUSINESS_RESULT_STATUSES = (AGENT_TERMINAL_STATES - SUCCEEDED_STATES) | {
    "blocked",
    "unknown",
    "pending_approval",
    "waiting_user",
    "waiting_approval",
}


def _reply_only(result: Any) -> bool:
    return isinstance(result, dict) and result.get("status") == "reply_completed" and not any(
        result.get(key) for key in ("pending_approval", "requires_reconciliation", "reconciliation_required", "error")
    )


def visible_chat_business_result(
    result: Any, *, payload: Any | None = None
) -> dict[str, Any] | None:
    """Return a UI-visible business result; hide completed casual turns with no facts."""
    if not isinstance(result, dict) or not result or _reply_only(result):
        return None
    evidence = _mapping(result.get("evidence"))
    ids = evidence.get("artifact_ids")
    tool = _mapping(_mapping(payload).get("toolCall"))
    status = _text(result.get("status"), limit=32)
    if (
        any(value not in (None, "", [], {}) for value in _mapping(result.get("facts")).values())
        or (isinstance(ids, list) and any(str(item).strip() for item in ids))
        or result.get("artifacts")
        or coerce_int(evidence.get("completed_tool_count")) > 0
        or result.get("pending_approval")
        or result.get("requires_reconciliation")
        or result.get("verified_operations")
        or status in _VISIBLE_BUSINESS_RESULT_STATUSES
        or (
            status == "completed"
            and _text(result.get("summary"))
            and any(str(value).strip() for value in tool.values() if value is not None)
        )
    ):
        return dict(result)
    return None


def _chat_sources(payload):
    for _ in range(3):
        if not isinstance(payload, dict):
            break
        yield payload
        payload = payload.get("data")


def extract_payload_business_result(payload: Any) -> dict[str, Any] | None:
    for source in _chat_sources(payload):
        for key in ("businessResult", "business_result"):
            visible = visible_chat_business_result(source.get(key), payload=payload)
            if visible is not None:
                return visible
    return None


def _without_reply_receipts(payload: dict, depth: int = 0) -> dict:
    clean = {k: v for k, v in payload.items()
             if k not in ("businessResult", "business_result") or not _reply_only(v)}
    if depth < 2 and isinstance(clean.get("data"), dict):
        clean["data"] = _without_reply_receipts(clean["data"], depth + 1)
    return clean


def _run_id_from_payload(payload: dict[str, Any]) -> str:
    for source in (payload, _mapping(payload.get("data"))):
        run_id = _text(source.get("run_id") or source.get("agent_run_id"), limit=96)
        if run_id:
            return run_id
    return ""


def attach_visible_business_result_to_chat_payload(
    payload: dict[str, Any],
    *,
    run: Any | None = None,
    repository: Any | None = None,
) -> dict[str, Any]:
    """Copy a meaningful terminal business result onto the live chat payload."""
    if not isinstance(payload, dict):
        return payload
    visible = extract_payload_business_result(payload)
    target = run
    explicit = any("businessResult" in row or "business_result" in row for row in _chat_sources(payload))
    if explicit:
        payload = _without_reply_receipts(payload)
        if visible is None and target is None:
            return payload
    if visible is None and target is None:
        run_id = _run_id_from_payload(payload)
        if run_id:
            repo = repository
            if repo is None:
                from app.application.agent_orchestrator.run_repository import (
                    get_agent_run_repository,
                )

                repo = get_agent_run_repository()
            target = repo.get(run_id) if repo is not None else None
    if visible is None and target is not None:
        final_output = getattr(target, "final_output", {})
        raw = final_output.get("business_result") if isinstance(final_output, dict) else None
        if not isinstance(raw, dict):
            raw = ensure_terminal_business_result(target)
        visible = visible_chat_business_result(raw)
    if visible is None:
        return payload
    attached = dict(payload)
    attached["businessResult"] = visible
    return attached


__all__ = [
    "BUSINESS_HARNESS_PROTOCOL",
    "TERMINAL_RUN_STATUSES",
    "ERP_ORDER_TOOL_NAME",
    "UNEXECUTED_ORDER_ERROR",
    "attach_visible_business_result_to_chat_payload",
    "ensure_business_harness_context",
    "ensure_terminal_business_result",
    "extract_payload_business_result",
    "forced_order_tool_choice",
    "harness_event_context",
    "mark_unexecuted_order_run",
    "order_write_requested",
    "visible_chat_business_result",
]
