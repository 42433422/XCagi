"""MCP 工具接入：把外部工具并入现有注册表与风险策略。

默认无配置文件即完全停用；发现结果缓存 5 分钟，避免每轮对话拉起子进程。
外部工具沿用现有权限、风险门、审批与租户边界，不新增旁路。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from copy import deepcopy
from dataclasses import asdict
from typing import Any

from xcagi_core import worker_session_id

from app.domain.autonomy.browser_policy import (
    BROWSER_OBSERVATIONS,
    browser_action_allowed,
)
from app.domain.shared_services import service_failure, service_success
from app.infrastructure.mcp.client import (
    RESOURCE_ACTIONS,
    McpToolInfo,
    call_tool,
    contract_digest,
    list_tools,
)
from app.infrastructure.mcp.config import McpServerConfig, load_server_configs, mcp_enabled
from app.utils.operational_errors import BOUNDARY_ERRORS

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 300.0
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"at": 0.0, "tools": {}, "servers": {}, "config_digest": ""}

_SLUG = re.compile(r"[^A-Za-z0-9_]+")


def _slug(value: str) -> str:
    cleaned = _SLUG.sub("_", str(value or "").strip()).strip("_")
    return cleaned.lower() or "server"


def tool_id_for(server_name: str) -> str:
    return f"mcp__{_slug(server_name)}"


def _is_read_only(info: McpToolInfo, config: McpServerConfig) -> bool:
    # Names and remote annotations are untrusted capability claims, not authorization.
    return info.name in config.read_only_tools and info.read_only is True


_RESOURCE_ACTION_SPECS: dict[str, dict[str, Any]] = {
    "mcp_list_resources": {
        "risk": "low",
        "idempotent": True,
        "read_only": True,
        "input_schema": {"type": "object", "additionalProperties": False},
        "required_params": [],
        "availability": "shared",
        "description": "列出该 MCP 服务器提供的资源",
    },
    "mcp_read_resource": {
        "risk": "low",
        "idempotent": True,
        "read_only": True,
        "input_schema": {
            "type": "object",
            "required": ["uri"],
            "properties": {"uri": {"type": "string", "minLength": 1}},
            "additionalProperties": False,
        },
        "required_params": ["uri"],
        "availability": "shared",
        "description": "读取该 MCP 服务器指定 uri 的资源",
    },
    "mcp_list_prompts": {
        "risk": "low",
        "idempotent": True,
        "read_only": True,
        "input_schema": {"type": "object", "additionalProperties": False},
        "required_params": [],
        "availability": "shared",
        "description": "列出该 MCP 服务器提供的提示词模板",
    },
    "mcp_get_prompt": {
        "risk": "low",
        "idempotent": True,
        "read_only": True,
        "input_schema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "arguments": {"type": "object", "additionalProperties": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        "required_params": ["name"],
        "availability": "shared",
        "description": "获取该 MCP 服务器指定提示词模板",
    },
}


def _action_spec(info: McpToolInfo, config: McpServerConfig) -> dict[str, Any]:
    read_only = _is_read_only(info, config) and (
        not config.browser or info.name in BROWSER_OBSERVATIONS
    )
    wire_schema = info.input_schema if isinstance(info.input_schema, dict) else {}
    schema = deepcopy(wire_schema)
    required = schema.get("required")
    required_params = (
        [str(item) for item in required if str(item).strip()] if isinstance(required, list) else []
    )
    description = info.description
    if config.browser and info.name not in BROWSER_OBSERVATIONS:
        from app.domain.autonomy.browser_evidence import BROWSER_POSTCONDITION_SCHEMA

        properties = schema.setdefault("properties", {})
        if "verification" in properties:
            raise ValueError("Browser wire schema collides with host verification field")
        properties["verification"] = deepcopy(BROWSER_POSTCONDITION_SCHEMA)
        required_params.append("verification")
        schema["required"] = list(required_params)
        description += (
            " 动作须附 verification 并经原审批。navigate 使用 kind=url 且 expected 等于请求 URL；"
            "其他写动作使用 kind=text，observation_call_id 引用同一父任务最新已核验 browser_snapshot。"
            "宿主写前回读确认文本尚不存在、ref仍有效，写后独立读取同一会话；仅证明可见页面状态。"
        )
    return {
        "risk": "low" if read_only else "high",
        "idempotent": read_only,
        "read_only": read_only,
        "input_schema": deepcopy(schema),
        "wire_input_schema": deepcopy(wire_schema),
        "mcp_contract_sha256": contract_digest(info),
        "required_params": required_params,
        "availability": "shared",
        "description": description,
        "timeout_seconds": config.timeout_seconds,
        **({} if read_only else {"requires_write_approval": True}),
    }


def _register_with_guard(tools: dict[str, Any]) -> None:
    from app.domain.autonomy.autonomy_guard import get_autonomy_guard

    guard = get_autonomy_guard()
    if guard is not _CACHE.get("policy_guard") or tools is not _CACHE["tools"]:
        guard.replace_mcp_tools(tools)
        _CACHE["policy_guard"] = guard


def _discover(
    configs: list[McpServerConfig],
) -> tuple[dict[str, Any], dict[str, McpServerConfig]]:
    # The configured identity must not depend on transport availability.
    # Reject aliases before starting any server or publishing any capability.
    configured_ids: set[str] = set()
    for config in configs:
        tool_id = tool_id_for(config.name)
        if tool_id in configured_ids:
            raise ValueError(f"Ambiguous MCP server identity: {config.name}")
        configured_ids.add(tool_id)

    tools: dict[str, Any] = {}
    servers: dict[str, McpServerConfig] = {}
    for config in configs:
        try:
            infos = list_tools(config)
        except BOUNDARY_ERRORS as exc:  # 单个服务器异常不影响其他服务器
            logger.warning("MCP 服务器 %s 不可用：%s", config.name, exc)
            continue
        resource_actions = getattr(infos, "resource_actions", ())
        if not infos and not resource_actions:
            continue
        tool_id = tool_id_for(config.name)
        # Validate the entire remote catalog before projecting any of its actions.
        # A conflict within one server must not erase distinct healthy servers.
        names = {info.name for info in infos}
        if len(names) != len(infos) or names.intersection(RESOURCE_ACTIONS):
            logger.warning("MCP 服务器 %s 动作目录存在重复或保留名称，未注册", config.name)
            continue
        actions: dict[str, Any] = {}
        for info in infos:
            actions[info.name] = _action_spec(info, config)
        for name in resource_actions:
            actions.setdefault(name, dict(_RESOURCE_ACTION_SPECS[name]))
        if config.allowed_tools is not None:
            actions = {name: spec for name, spec in actions.items() if name in config.allowed_tools}
            from app.application.tools.mcp.input_grants import TOOL_ID

            if tool_id == TOOL_ID:
                actions = {name: spec for name, spec in actions.items() if spec.get("read_only") is True}

            if config.browser and "browser_snapshot" not in actions:
                actions = {
                    name: spec for name, spec in actions.items() if name in BROWSER_OBSERVATIONS
                }
            if not actions or (
                config.session_mode == "persistent"
                and not actions.keys() & set(config.session_start_tools)
            ):
                continue
        from app.application.tools.mcp.input_grants import TOOL_ID as MANAGED_INPUT_TOOL

        if tool_id == MANAGED_INPUT_TOOL:
            description = (
                f"X 官方开发文档公开只读检索（外部 MCP 服务器 {config.name}，{len(actions)} 个工具）。"
                "仅限公开文档；不含 X 帖子搜索、发帖、客户联系或付费调用。"
            )
        else:
            description = (
                f"外部 MCP 服务器 {config.name}（{len(actions)} 个工具）"
                + (
                    "。Xiaox 按实际 browser_snapshot 发现 ref 并逐个提交明确动作；"
                    "同一受信父任务共享会话，每次写入独立审批和回读，不能猜测 ref 或重放未知结果。"
                    if config.browser and config.session_mode == "persistent"
                    else ""
                )
            )
        tools[tool_id] = {
            "description": description,
            "availability": "shared",
            "actions": actions,
        }
        servers[tool_id] = config
    return tools, servers


def _current_configs() -> list[McpServerConfig]:
    if not mcp_enabled():
        return []
    configs = load_server_configs()
    from app.application.tools.mcp.input_grants import (
        TOOL_ID,
        any_active_input_grant,
        managed_config,
    )

    # This identity is reserved for the fixed credential-free public preset.
    # A legacy operator cannot replace it with a command, private URL or headers.
    configs = [config for config in configs if tool_id_for(config.name) != TOOL_ID]
    if any_active_input_grant():
        fixed = managed_config()
        if fixed is not None:
            configs.append(fixed)
    return configs


def config_digest(configs: list[McpServerConfig]) -> str:
    return hashlib.sha256(
        json.dumps([asdict(config) for config in configs], sort_keys=True).encode()
    ).hexdigest()


def input_status(*, include_managed: bool = False) -> dict[str, Any]:
    """Read the actual registry cache; never launch a subprocess or contact an endpoint."""
    current = time.time()
    enabled = mcp_enabled()
    configs = _current_configs() if enabled else []
    from app.application.tools.mcp.input_grants import TOOL_ID

    with _CACHE_LOCK:
        digest = config_digest(configs)
        fresh = (
            bool(_CACHE["at"]) and _CACHE["config_digest"] == digest
            and 0 <= current - float(_CACHE["at"]) < _CACHE_TTL_SECONDS
        )
        # Only names/actions from the current config digest are valid. Don't leak
        # endpoint URLs, command arguments, credentials, schemas or raw errors.
        discovered = _CACHE["tools"] if fresh else {}
        identities = [tool_id_for(config.name) for config in configs]
        rows = []
        for config, tool_id in zip(configs, identities, strict=True):
            if tool_id == TOOL_ID and not include_managed:
                continue
            ambiguous = identities.count(tool_id) > 1
            actions = discovered.get(tool_id, {}).get("actions", {}) if not ambiguous else {}
            rows.append({
                "id": tool_id,
                "transport": config.transport,
                "status": "identity_conflict" if ambiguous else (
                    "discovered" if actions else "unavailable" if fresh else "not_observed"
                ),
                "scope": "operator_configuration",
                "tools": [
                    {"name": name, "read_only": spec.get("read_only") is True}
                    for name, spec in sorted(actions.items())
                ],
            })
        return service_success(
            enabled=enabled,
            sampled_at=float(_CACHE["at"]) if fresh else None,
            management="operator_configuration",
            servers=rows,
        )


def _snapshot(now: float | None = None) -> tuple[dict[str, Any], dict[str, McpServerConfig]]:
    current = time.time() if now is None else now
    with _CACHE_LOCK:
        try:
            configs = _current_configs()
            digest = config_digest(configs)
            if (
                _CACHE["at"]
                and _CACHE["config_digest"] == digest
                and current - float(_CACHE["at"]) < _CACHE_TTL_SECONDS
            ):
                _register_with_guard(_CACHE["tools"])
                return _CACHE["tools"], _CACHE["servers"]
            tools, servers = _discover(configs)
            _register_with_guard(tools)
        except BOUNDARY_ERRORS:
            _CACHE.update(at=0.0, tools={}, servers={}, config_digest="")
            _register_with_guard({})
            raise
        _CACHE.update(at=current, tools=tools, servers=servers, config_digest=digest)
        return tools, servers


def merge_mcp_tools(registry: dict[str, Any]) -> dict[str, Any]:
    """把已发现的外部工具并入工作流注册表；无配置时原样返回。"""
    registry = {key: value for key, value in registry.items() if not key.startswith("mcp__")}
    try:
        tools, _servers = _snapshot()
    except BOUNDARY_ERRORS as exc:
        logger.warning("MCP 工具发现失败，按无外部工具运行：%s", exc)
        return registry
    if not tools:
        return registry
    merged = dict(registry)
    for tool_id, meta in tools.items():
        merged[tool_id] = deepcopy(meta)
    return merged


def call_mcp_tool(
    tool_id: str,
    action: str,
    params: dict[str, Any] | None = None,
    *,
    runtime_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行外部 MCP 工具；未发现或已过期时返回明确错误。"""
    from app.application.tools.mcp.input_grants import TOOL_ID as MANAGED_INPUT_TOOL

    if tool_id == MANAGED_INPUT_TOOL:
        from app.application.tools.mcp.input_grants import live_input_allowed

        if not live_input_allowed(runtime_context or {}, tool_id, action):
            return service_failure(error_code="mcp_input_scope_denied", retryable=False)
    try:
        tools, servers = _snapshot()
    except BOUNDARY_ERRORS as exc:
        return service_failure(message=f"外部工具不可用：{exc}")
    if not mcp_enabled():
        return service_failure(message="外部 MCP 工具已停用")
    config = servers.get(str(tool_id))
    if config is None or str(action) not in tools.get(str(tool_id), {}).get("actions", {}):
        return service_failure(message=f"外部工具或动作未注册：{tool_id}.{action}")
    arguments = {
        key: value for key, value in dict(params or {}).items() if not str(key).startswith("_")
    }
    if config.browser:
        if not browser_action_allowed(str(action), arguments):
            return service_failure(
                error_code="mcp_browser_action_rejected",
                message="浏览器动作或参数超出已启用的页面操作范围",
                retryable=False,
            )
    spec = tools[str(tool_id)]["actions"][str(action)]
    from app.application.agent_orchestrator.tool_spec import validate_schema_object

    valid, message = validate_schema_object(spec.get("input_schema") or {}, arguments)
    if not valid:
        return service_failure(error_code="mcp_arguments_invalid", message=message, retryable=False)
    if config.browser and action not in BROWSER_OBSERVATIONS:
        try:
            from app.application.agent_orchestrator.verification_surface import (
                execution_surface_binding,
            )
            from app.application.tools.surface_authority import require_surface_authority
            from app.domain.task_lifecycle.agent_runtime_contract import (
                canonical_digest as canonical_hash,
            )

            _actor, run = require_surface_authority(
                tool_id, action, arguments, runtime_context or {}, approval_required=True
            )
            binding = execution_surface_binding(run, arguments, runtime_context or {})
            call = next(
                (item for item in run.tool_calls if item.call_id == binding.get("call_id")), None
            )
            acceptance = (
                (call.metadata.get("verification_contract") or {}).get("surface_acceptance")
                if call
                else None
            )
            if (
                not isinstance(acceptance, dict)
                or acceptance.get("scope") != "live_page_assertion"
                or acceptance.get("config_sha256") != canonical_hash(asdict(config))
                or acceptance.get("session_scope") != mcp_session_scope(runtime_context or {})
            ):
                raise PermissionError("browser has no original frozen postcondition")
        except (ValueError, PermissionError):
            return service_failure(
                error_code="mcp_browser_verification_required",
                execution_status="not_started",
                retryable=False,
                message="浏览器动作缺少当前账号的原审批、页面观察或有效后置条件，未执行。",
            )
        arguments.pop("verification", None)
        valid, message = validate_schema_object(spec.get("wire_input_schema") or {}, arguments)
        if not valid:
            return service_failure(
                error_code="mcp_arguments_invalid",
                execution_status="not_started",
                message=message,
                retryable=False,
            )
    options: dict[str, Any] = {"retry_safe": spec.get("idempotent") is True}
    if config.session_mode == "persistent":
        context = dict(runtime_context or {})
        scope = mcp_session_scope(context)
        if not scope:
            return service_failure(
                error_code="mcp_session_scope_required",
                message="有状态工具需要服务端企业、用户与运行身份",
                retryable=False,
            )
        options["session_scope"] = scope
        if action not in RESOURCE_ACTIONS:
            options["expected_contract"] = spec["mcp_contract_sha256"]

            def still_configured() -> bool:
                return mcp_enabled() and [
                    entry for entry in load_server_configs() if tool_id_for(entry.name) == tool_id
                ] == [config]

            options["confirm_catalog_config"] = still_configured
        try:
            outputs = (
                browser_session_outputs(context, str(tool_id))
                if config.browser
                else list((context.get("node_outputs") or {}).values())
            )
        except (PermissionError, ValueError):
            return service_failure(
                error_code="mcp_session_scope_required",
                execution_status="not_started",
                retryable=False,
            )
        original_session = worker_session_id(outputs, config.name)
        if original_session is None:
            return service_failure(
                error_code="mcp_session_lost",
                message="原任务包含不一致的浏览器会话，需核对后重新开始",
                retryable=False,
                reconciliation_required=True,
            )
        if original_session:
            options["expected_session_id"] = original_session
    if tool_id == MANAGED_INPUT_TOOL:
        from app.application.tools.mcp.input_grants import managed_config

        def still_managed() -> bool:
            return (
                config == managed_config() and mcp_enabled()
                and live_input_allowed(runtime_context or {}, tool_id, action)
            )

        if not still_managed() or spec.get("read_only") is not True:
            return service_failure(error_code="mcp_input_scope_denied", retryable=False)
        options.update(
            expected_contract=spec.get("mcp_contract_sha256"),
            confirm_catalog_config=still_managed,
            retry_safe=False,
        )
    result = call_tool(config, str(action), arguments, **options)
    structured = result.get("structured_content", result.get("structuredContent"))
    if action in RESOURCE_ACTIONS or not isinstance(structured, dict):
        return result
    from app.domain.task_lifecycle.results import (
        execution_queue_pending,
        normalize_execution_result,
    )

    # MCP delivery is not business completion. Classify the explicit protocol
    # envelope through the same contract as employee/Mod results; ``data`` keeps
    # ordinary order/customer status fields from becoming task-control states.
    envelope = {**result, "data": structured}
    pending = execution_queue_pending(envelope)
    if pending is None:
        return {
            **result,
            "success": False,
            "outcome": "unknown",
            "reconciliation_required": True,
            "retryable": False,
        }
    if pending and pending != "unknown":
        return {**result, "success": False, "execution_state": pending, "retryable": False}
    normalized = normalize_execution_result(envelope)
    if normalized.get("success") is not False:
        return result
    return {
        **result,
        **{
            key: normalized[key]
            for key in ("success", "message", "outcome", "reconciliation_required")
            if key in normalized
        },
        "retryable": False,
    }


def mcp_session_scope(context: dict[str, Any]) -> str:
    """Only trusted executor context can bind a browser; model arguments cannot."""
    identity = [str(context.get(key) or "").strip() for key in ("tenant_id", "user_id", "run_id")]
    if context.get("source") == "xiaox_runtime" and context.get("parent_run_id"):
        from app.infrastructure.xiaox.receipts import action_parent

        try:
            parent = action_parent(context)
        except (ValueError, PermissionError):
            return ""
        if parent is None:
            return ""
        identity[2] = parent[1].run_id
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest() if all(identity) else ""


def browser_session_outputs(context: dict, tool_id: str) -> list[dict]:
    from app.infrastructure.xiaox.receipts import browser_action_receipts

    outputs = context.get("node_outputs")
    current = [
        value
        for value in (outputs.values() if isinstance(outputs, dict) else [])
        if isinstance(value, dict)
    ]
    return [row["record"].output for row in browser_action_receipts(context, tool_id)] + current


def browser_server_config(tool_id: str) -> McpServerConfig | None:
    """A remote tool name/annotation cannot opt itself into the browser runtime."""
    if not mcp_enabled():
        return None
    _tools, servers = _snapshot()
    config = servers.get(str(tool_id))
    return config if config and config.browser and config.session_mode == "persistent" else None


def release_run_browser_sessions(context: dict[str, Any]) -> int:
    from app.application.agent_orchestrator.browser_tool_process import close_browser_worker_scope
    from app.infrastructure.mcp.client import close_scope

    if context.get("source") == "xiaox_runtime" and context.get("parent_run_id"):
        # A dynamic child does not own the shared parent session lifetime.
        return 0

    scope = mcp_session_scope(context)
    if not scope:
        return 0
    return close_browser_worker_scope(scope) + close_scope(scope)


def reset_mcp_cache_for_tests() -> None:
    with _CACHE_LOCK:
        _CACHE.update(at=0.0, tools={}, servers={}, config_digest="")


__all__ = [
    "call_mcp_tool",
    "merge_mcp_tools",
    "reset_mcp_cache_for_tests",
    "tool_id_for",
]
