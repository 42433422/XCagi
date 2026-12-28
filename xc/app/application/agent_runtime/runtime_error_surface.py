"""Safe chat-visible setup and execution failures shared by legacy and Xiaox runtime migrations."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from xcagi_core import execution_message, gateway_message

if TYPE_CHECKING:
    from app.application.agent_runtime.configuration import RuntimeSetupError

RUNTIME_SETUP_BLOCKED = "运行配置未通过检查，请在模型设置中核对模型和入口配置，勿重复提交原任务。"

_QUALIFICATION_ERRORS = {
    "runtime_qualification_required": "当前路由的运行验收尚未完成。",
    "runtime_qualification_failed": "当前模型尚未通过独立运行验收。",
    "runtime_qualification_unavailable": "本机 Xiaox 运行组件不可用，请检查安装。",
    "runtime_qualification_evidence_missing": "模型的流式、工具、压缩或恢复检查尚未全部通过。",
    "runtime_qualification_config_invalid": "本机运行验收目录无效，请检查私有数据目录。",
    "runtime_qualification_limit": "运行验收已达到调用或响应上限。",
    "runtime_qualification_interrupted": "上次运行验收已中断，调用结果尚未核清，请确认后重新验收。",
    "runtime_host_changed": "验收期间本机版本已变化，请重启应用后重新验收。",
    "runtime_billing_evidence_missing": "无法核对模型计费回执，请检查平台模型计费配置。",
    "runtime_usage_evidence_missing": "模型未返回有效用量，请检查网关的用量回执。",
    "runtime_network_denial_unverified": "模型出口访问限制未通过检查，请检查本机运行组件。",
    "runtime_upstream_attempts_unverified": "无法核实固定上游且关闭备用路由，请检查模型网关配置。",
    "runtime_stream_evidence_missing": "模型未通过 Responses 流式协议检查。",
    "runtime_model_identity_mismatch": "模型响应标识与已保存的上游配置不一致。",
    "runtime_model_response_failed": "模型响应失败，请检查已保存的模型配置。",
    "runtime_model_probe_failed": "模型验收请求未完成，请检查模型网关连接。",
    "runtime_model_quota_exhausted": "当前模型供应商的用量额度已用尽。",
    "runtime_model_account_overdue": "供应商账号欠费，请更换已授权的可用模型或联系供应商恢复账号。",
    "runtime_qualification_receipt_pending": "后台正在核对原模型验收请求，保留原请求及用量记录。",
    "runtime_qualification_receipt_unknown": "原模型验收到达对账时限，终态仍待确认，原请求已保留。",
    "runtime_qualification_receipt_unavailable": "原验收请求已结束，缺少可用于验收的完整执行证据。",
    "runtime_probe_turn_failed": "固定执行器未完成工具调用或原任务恢复检查。",
    "runtime_vision_probe_failed": "当前模型未完成图片验收请求。",
    "runtime_vision_evidence_missing": "当前模型未通过图片识别验收。",
    "runtime_probe_receipt_missing": "无法核验隔离测试的实际操作回执。",
}


_RECEIPT_PROBLEMS = {
    "invalid_binding": "原验收请求的路由绑定无法核实。",
    "read_timeout": "读取原验收回执超时。",
    "read_unavailable": "原验收回执服务暂不可达。",
    "access_denied": "原验收回执的账号访问未通过。",
    "not_found": "未查到原验收回执；不能据此确认未执行。",
    "invalid_response": "回执服务返回了无法核验的响应。",
    "identity_mismatch": "原请求或模型身份未匹配。",
    "processing": "原验收请求仍在处理。",
    "settling": "原验收请求仍在结算。",
    "receipt_missing": "原结算已超出正常恢复时限且缺少回执，仍需独立核对账务，不能自动重复执行。",
    "terminal_unverified": "原验收请求缺少已核实终态。",
    "proof_unverified": "原验收回执缺少有效的模型、用量或计费证据。",
}


_PENDING_RECEIPTS = (
    "runtime_qualification_receipt_pending",
    "runtime_qualification_receipt_unknown",
)


def _checks(values):
    from app.infrastructure.xiaox.policy import QUALIFICATION_CHECKS

    if not isinstance(values, dict):
        return {}
    return {k: values[k] for k in QUALIFICATION_CHECKS if values.get(k) in ("PASS", "FAIL")}


def _qualification_failure(
    result: dict, *, retry_hint: str | None = None, receipt_problem: str = ""
) -> RuntimeSetupError:
    from app.application.agent_runtime.configuration import RuntimeSetupError

    code = result.get("error_code")
    if not isinstance(code, str) or code not in _QUALIFICATION_ERRORS:
        code = "runtime_qualification_required"
    hint = "" if code in _PENDING_RECEIPTS else retry_hint or "请核对模型设置及服务商状态。"
    if code == "runtime_model_probe_failed":
        if not retry_hint:
            hint = (
                "若仍失败，请从原账号的模型设置重试。命令行仅适用于已登录同一实例的企业或个人账号。"
            )
        host = result.get("host_identity")
        sha = host.get("git_sha") if isinstance(host, dict) else None
        if isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha):
            hint = f"该记录对应版本 {sha[:9]}，请先核对当前版本的验收状态。" + hint
    return RuntimeSetupError(
        code,
        _QUALIFICATION_ERRORS[code] + _RECEIPT_PROBLEMS.get(receipt_problem, "") + hint,
        checks=_checks(result.get("checks")),
        receipt_problem=receipt_problem,
    )


# Database-driver diagnostics are private, including statements and bound values.
# Do not classify ordinary SQL examples as errors merely because they contain SQL.
_DATABASE_DIAGNOSTIC = re.compile(
    r"(?:\b(?:psycopg2?|sqlalchemy)\.(?:errors|exc)\."
    r"|\b(?:sqlite3|asyncpg)\.(?:[A-Za-z]+Error|exceptions\.)"
    r"|\[\s*(?:SQL|parameters)\s*:|\bsqlalche\.me/e/)",
    re.IGNORECASE,
)
CHAT_DATABASE_ERROR = "CHAT_DATABASE_ERROR"
_CHAT_DATABASE_MESSAGE = "CHAT_DATABASE_ERROR：数据库服务异常，请联系管理员核对。"


def redact_chat_database_errors(value: Any) -> Any:
    """Project recognizable DB error diagnostics, never change execution facts."""
    if isinstance(value, str):
        return _CHAT_DATABASE_MESSAGE if _DATABASE_DIAGNOSTIC.search(value) else value
    if isinstance(value, dict):
        return {key: redact_chat_database_errors(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_chat_database_errors(item) for item in value]
    return value


def chat_database_exception_message(error: Exception) -> str:
    from sqlalchemy.exc import SQLAlchemyError

    if isinstance(error, SQLAlchemyError) or _DATABASE_DIAGNOSTIC.search(str(error)):
        return _CHAT_DATABASE_MESSAGE
    # Unexpected server exceptions must not be copied into a public SSE error.
    return "CHAT_INTERNAL_ERROR：对话执行失败，请联系管理员核对。"


_BUSINESS_SIGNALS = ("business_completed", "verified_operations", "business_receipts")
_WAIT_SIGNALS = ("pending_approval", "needs_user_input")
_STARTED_SIGNALS = (*_BUSINESS_SIGNALS, *_WAIT_SIGNALS, "tool_calls")


def runtime_explicitly_not_started(
    result: dict[str, Any], *, state: str, reconciling: bool, setup_blocked: bool = False
) -> bool:
    return (
        result.get("execution_started", not setup_blocked) is False
        and result.get("ok") is False
        and state in {"failed", "blocked"}
        and not reconciling
        and not any(map(result.get, _STARTED_SIGNALS))
    )


def _string(value):
    return value if isinstance(value, str) and value.isascii() else ""


def gateway_failure_message(
    result: dict[str, Any], *, reconciling: bool, not_started: bool, fallback: str
) -> str:
    """Forward only host stage codes after preserving existing business evidence."""
    if result.get("ok") is not False:
        return fallback
    stage = result.get("failure_stage")
    if result.get("error_code") == "runtime_policy_blocked":
        if (
            stage == "runtime_setup"
            and result.get("execution_state") == "blocked"
            and not reconciling
            and not any(map(result.get, (*_STARTED_SIGNALS, "output", "execution_started")))
        ):
            return RUNTIME_SETUP_BLOCKED
        return fallback
    if result.get("error_code") != "runtime_unavailable":
        return fallback
    if not reconciling and (
        any(map(result.get, (*_BUSINESS_SIGNALS, "output")))
        or fallback not in ("", "运行未能完成，原任务状态与回执已保留", "本轮执行未完成")
    ):
        return fallback
    kind = _string(result.get("failure_kind"))
    return gateway_message(_string(stage), kind, reconciling, not_started) or fallback


def apply_setup_failure(
    result: dict[str, Any],
    error: Exception,
    *,
    stage: str,
    admitted: bool,
    resuming: bool,
    has_parent: bool,
) -> None:
    """Keep specific setup receipts and avoid inferring the outcome of a previous attempt."""
    from app.application.agent_runtime.configuration import RuntimeSetupError

    if isinstance(error, RuntimeSetupError):
        result.update(
            failure_stage="runtime_setup", resume_required=resuming, execution_state="blocked"
        )
        if error.receipt_problem:
            result["receipt_problem"] = error.receipt_problem
        if stage == "runtime_setup" and not resuming and not has_parent and not admitted:
            result["execution_started"] = False
    elif (
        stage == "runtime_setup"
        and not admitted
        and result["error_code"] == "runtime_policy_blocked"
    ):
        result.update(failure_stage="runtime_setup", error=RUNTIME_SETUP_BLOCKED)


def apply_native_capability_rejection(result: dict[str, Any], *, pending_model: bool) -> bool:
    """Unify an explicit local 422 without overriding uncertain receipts."""
    if (
        result.get("execution_state") != "failed"
        or result.get("reconciliation_required")
        or pending_model
        or result.get("error_code")
        in ("model_call_budget_exhausted", "tool_call_budget_exhausted", "tool_loop_detected")
    ):
        return False
    terminal = next(
        (
            event
            for event in reversed(result.get("trajectory") or [])
            if event.get("event") == "turn/completed"
            and event.get("turn_id") == result.get("turn_id")
            and event.get("native_error_code")
            in ("model_capability_unverified", "qualification_host_changed")
        ),
        None,
    )
    if terminal is None:
        return False
    message = (
        "程序版本已变化，请重启客户端，原任务与回执已保留。"
        if terminal["native_error_code"] == "qualification_host_changed"
        else "当前模型不支持本次请求所需的能力，原任务与回执已保留。"
    )
    result.update(
        ok=False,
        business_completed=False,
        reply_completed=False,
        runtime_completed=False,
        execution_state="blocked",
        exit_status="runtime_qualification_required",
        error_code="runtime_qualification_required",
        error=message,
        output=message,
        failure_stage="runtime_setup",
        failure_kind="runtime_qualification_required",
        failure_reason=message,
        retryable=False,
        resume_required=False,
        **(
            {"required_capabilities": terminal["native_required_capabilities"]}
            if terminal.get("native_required_capabilities")
            else {}
        ),
    )
    return True


def public_runtime_failure(error: Exception) -> dict[str, Any]:
    """Publish a stable error code, not a private model/token/host exception."""
    from app.application.agent_runtime import configuration

    # No unknown exception is exposed by this helper.
    if not isinstance(error, configuration.RuntimePolicyError):
        raise TypeError("runtime policy error required")
    messages = {
        **_QUALIFICATION_ERRORS,
        "runtime_not_qualified": "模型运行配置不可用，请检查模型设置或联系部署管理员。",
        "runtime_configuration_required": "请核对模型设置",
        "runtime_login_required": "当前账号登录已失效，请重新登录后继续原任务。",
        "runtime_account_model_required": "请在模型设置中选择当前账号可用的平台模型或自带密钥模型。",
        "runtime_storage_invalid": "运行状态无法读取，请检查本机数据目录权限。",
        "runtime_qualification_in_progress": "当前模型正在完成运行验收，请稍后继续。",
        "runtime_changed": "原任务的模型配置已变化，请恢复原路由后继续；任务和回执已保留。",
        "runtime_platform_unavailable": "平台模型配置暂时无法读取，请检查网络后重试。",
        "runtime_host_unverified": "本机版本身份无法核验，请检查安装包或部署版本记录。",
    }
    error_code = getattr(error, "code", None)
    code = (
        error_code
        if isinstance(error_code, str) and error_code in messages
        else "runtime_not_qualified"
    )
    receipt_problem = getattr(error, "receipt_problem", "")
    note = _RECEIPT_PROBLEMS.get(_string(receipt_problem), "") if code in _PENDING_RECEIPTS else ""
    return {
        "error_code": code,
        "message": messages[code] + note,
        **({"receipt_problem": receipt_problem} if note else {}),
        "checks": _checks(getattr(error, "checks", {})),
    }


def actionable_execution_failure(result: dict[str, Any], *, state: str, text: str) -> str:
    """Improve only generic terminal failure copy, without changing the receipt."""
    text = redact_chat_database_errors(text)
    if (
        result.get("ok") is not False
        or state not in {"failed", "blocked", "timed_out"}
        or result.get("business_completed") is True
        or result.get("verified_operations") is True
        or any(map(result.get, _WAIT_SIGNALS))
        or result.get("reconciliation_required")
        or result.get("business_receipts")
    ):
        return text
    from app.domain.task_lifecycle.agent_runtime_results import INCOMPLETE_GOAL_MESSAGE

    if not text.isprintable() and not text.strip().isprintable():
        return text
    codes = tuple(_string(result.get(k)) for k in ("error_code", "failure_kind", "exit_status"))
    stage = _string(result.get("failure_stage"))
    return (
        execution_message(text.strip().rstrip("。"), text == INCOMPLETE_GOAL_MESSAGE, stage, codes)
        or text
    )
