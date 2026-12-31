"""AIOPEN 开放平台路由（toA：面向外部 AI Agent）。

业务能力复用统一契约、账号授权与任务执行链：

- ``GET  /api/aiopen/manifest`` — 工具目录（公开，无需 Key）
- ``GET  /api/aiopen/guide`` — 接入说明（公开；供其他 AI 阅读后自行配置 MCP）
- ``POST /api/aiopen/invoke`` — REST 通用工具调用 ``{tool, args}``（需 ``X-AIOPEN-Key``）
- ``POST /api/aiopen/mcp`` — MCP Streamable HTTP 端点（JSON-RPC 2.0：
  initialize / tools/list / tools/call / ping；无状态 application/json 应答）
- ``GET/POST/DELETE /api/aiopen/keys`` — 面板管理运行时 API Key
- ``GET  /api/aiopen/panel`` + ``POST /api/aiopen/whitelist|config|control`` — 控制台
- ``WS   /api/aiopen/ws`` — 前端 screen 端（虚拟光标）连接

旧 Qclaw 调用方已迁移到本路由，旧路由实现已移除。
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    Body,
    Depends,
    Header,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.application.agent_orchestrator.chat_trace import create_chat_trace_run
from app.application.aiopen.catalog_builder import (
    entity_schema,
    find_operation,
    get_catalog,
)
from app.application.aiopen.knowledge import catalog_coverage
from app.application.aiopen.resources import (
    list_resource_templates,
    list_resources,
    read_resource,
)
from app.application.aiopen.service import (
    AIOPEN_STATE,
    MCP_DEFAULT_PROTOCOL_VERSION,
    MCP_PROTOCOL_VERSIONS,
    aiopen_manifest,
    api_key_usage_recent,
    api_key_usage_summary,
    authorize_api_key,
    build_aiopen_guide,
    build_mcp_install_bundle,
    format_tool_result_text,
    generate_api_key,
    invoke_tool,
    is_path_whitelisted,
    list_api_keys,
    record_api_key_use,
    required_operation_scope,
    revoke_api_key,
    revoke_owned_directory_keys,
    seed_capability_whitelist,
)
from app.domain.aiopen.principal import ScreenPrincipal
from app.fastapi_routes._route_helpers import route_failure, route_success
from app.fastapi_routes.aiopen_access_dependency import bind_aiopen_principal
from app.fastapi_routes.aiopen_route_support import (
    DENY_STATUS as _DENY_STATUS,
)
from app.fastapi_routes.aiopen_route_support import (
    create_client_router,
    handle_mcp_message,
    retired_openclaw_chat_response,
    safe_control_payload,
    trace_control_result,
    trace_tool_call,
)
from app.fastapi_routes.aiopen_route_support import (
    denied_response as _denied_response,
)
from app.fastapi_routes.aiopen_route_support import (
    jsonrpc_error as _jsonrpc_error,
)
from app.fastapi_routes.aiopen_route_support import (
    mcp_response_headers as _mcp_response_headers,
)
from app.fastapi_routes.aiopen_route_support import (
    resolve_mcp_protocol_version as _resolve_mcp_protocol_version,
)
from app.fastapi_routes.aiopen_route_support import (
    wrap_mcp_json as _wrap_mcp_json,
)
from app.infrastructure.aiopen.cursor_hub import aiopen_cursor_hub
from app.infrastructure.auth.dependencies import (
    get_logged_in_user,
    require_admin_user,
    resolve_session_user,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

router = APIRouter(tags=["aiopen"], dependencies=[Depends(bind_aiopen_principal)])

AiOpenKeyHeader = Annotated[str | None, Header(alias="X-AIOPEN-Key")]


def _trace_aiopen_tool_call(
    *,
    route: str,
    channel: str,
    tool: str,
    args: dict[str, Any],
    result: dict[str, Any],
    user_id: str = "",
) -> str:
    from app.infrastructure.aiopen.principal_context import current_execution_context

    return trace_tool_call(
        route=route,
        channel=channel,
        tool=tool,
        args=args,
        result=result,
        create_trace_run=create_chat_trace_run,
        logger=logger,
        user_id=str(current_execution_context().get("user_id") or user_id),
    )


def _safe_aiopen_control_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return safe_control_payload(payload)


def _trace_aiopen_control_result(
    payload: dict[str, Any],
    *,
    route: str,
    action: str,
    body: dict[str, Any] | None = None,
    channel: str = "aiopen_control",
    intent: str = "aiopen_control_update",
    user_id: str = "",
) -> dict[str, Any]:
    return trace_control_result(
        payload,
        route=route,
        action=action,
        create_trace_run=create_chat_trace_run,
        logger=logger,
        body=body,
        channel=channel,
        intent=intent,
        user_id=user_id,
    )


# ---------------------------------------------------------------------------
# 公开：manifest
# ---------------------------------------------------------------------------


router.include_router(create_client_router(_trace_aiopen_control_result, get_logged_in_user))


@router.get("/api/aiopen/manifest")
def aiopen_manifest_route():
    return {"success": True, **aiopen_manifest()}


@router.get("/api/aiopen/guide")
def aiopen_guide_route(
    request: Request,
    format: str = Query(default="json", alias="format"),
):
    """公开接入说明：其他 AI Agent 读取后可自行完成 MCP 配置。

    - ``format=json``（默认）：JSON，含 ``markdown`` / ``mcp_config_template`` / ``prompt_for_user``
    - ``format=markdown`` 或 ``format=text``：纯 Markdown 文本，便于 AI 直接阅读
    """
    base = str(request.base_url).rstrip("/")
    payload = build_aiopen_guide(base)
    fmt = str(format or "json").strip().lower()
    if fmt in {"markdown", "text", "md"}:
        return PlainTextResponse(payload["markdown"], media_type="text/markdown; charset=utf-8")
    return payload


@router.get("/api/aiopen/install")
def aiopen_install_route(request: Request, key: str = Query(default="")):
    """公开：MCP 安装包（Cursor deep link / stdio / mcp-remote 多种方式）。"""
    base = str(request.base_url).rstrip("/")
    bundle = build_mcp_install_bundle(base, api_key=str(key or "").strip())
    manifest = aiopen_manifest()
    return {
        "success": True,
        "tool_count": len(manifest["tools"]),
        "protocol_versions": list(MCP_PROTOCOL_VERSIONS),
        **bundle,
    }


# ---------------------------------------------------------------------------
# REST 通用调用
# ---------------------------------------------------------------------------


@router.post("/api/aiopen/invoke")
async def aiopen_invoke(
    request: Request,
    x_aiopen_key: AiOpenKeyHeader = None,
    body: dict = Body(default_factory=dict),
):
    tool = str(body.get("tool") or "").strip()
    raw_args = body.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    if not tool:
        return route_failure(400, message="tool 不能为空")
    decision = _authorize_tool_call(request.app, x_aiopen_key, tool, args)
    if not decision.get("ok"):
        return _denied_response(decision)
    started = time.perf_counter()
    result = await invoke_tool(tool, args, request.app)
    status = 200
    if result.get("code") in {
        "ROUTE_NOT_WHITELISTED",
        "SCREEN_NOT_AUTHORIZED",
        "SCREEN_PRINCIPAL_REQUIRED",
    }:
        status = 403
    elif result.get("code") == "UNKNOWN_TOOL":
        status = 404
    record_api_key_use(
        x_aiopen_key,
        tool,
        channel="rest",
        ok=status == 200 and safe_control_payload(result).get("success") is True,
        duration_ms=(time.perf_counter() - started) * 1000,
    )
    payload = {"tool": tool, **result}
    run_id = str(
        result.get("run_id") or result.get("agent_run_id") or ""
    ) or _trace_aiopen_tool_call(
        route="/api/aiopen/invoke",
        channel="aiopen_invoke",
        tool=tool,
        args=args,
        result=result,
        user_id="aiopen-api-key",
    )
    if run_id:
        payload["run_id"] = run_id
        payload["agent_run_id"] = run_id
    return JSONResponse(payload, status_code=status)


# ---------------------------------------------------------------------------
# MCP Streamable HTTP（JSON-RPC 2.0）
# ---------------------------------------------------------------------------


async def _handle_mcp_message(
    msg: dict[str, Any], app: Any, protocol_version: str
) -> dict[str, Any] | None:
    """处理单条 JSON-RPC 消息；notification（无 id）返回 None。"""
    return await handle_mcp_message(
        msg,
        app,
        protocol_version,
        manifest=aiopen_manifest,
        invoke=invoke_tool,
        format_result=format_tool_result_text,
        trace_call=_trace_aiopen_tool_call,
        resources={
            "list": list_resources,
            "templates": list_resource_templates,
            "read": read_resource,
        },
    )


def _mcp_tool_name(msg: dict[str, Any]) -> str:
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    return str((params or {}).get("name") or "").strip()


def _authorize_tool_call(
    app: Any, key: str | None, tool: str, args: dict[str, Any]
) -> dict[str, Any]:
    """operation_call 按目标 operation 的 scope 鉴权，其余工具按工具名。"""
    scope = required_operation_scope(app, tool, args)
    return authorize_api_key(key, scope or tool)


def _mcp_authorize(msg: dict[str, Any], key: str | None, app: Any) -> dict[str, Any] | None:
    """仅对 tools/call 做 Key 策略校验；其余方法沿用原有鉴权。"""
    if msg.get("method") != "tools/call":
        return None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    raw_args = (params or {}).get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    decision = _authorize_tool_call(app, key, _mcp_tool_name(msg), args)
    return None if decision.get("ok") else decision


def _record_mcp_call(
    key: str | None, msg: dict[str, Any], started: float, response: dict[str, Any] | None
) -> None:
    if msg.get("method") != "tools/call":
        return
    result = response.get("result") if isinstance(response, dict) else None
    record_api_key_use(
        key,
        _mcp_tool_name(msg),
        channel="mcp",
        ok=(
            response is not None
            and isinstance(result, dict)
            and result.get("isError") is False
            and not response.get("error")
        ),
        duration_ms=(time.perf_counter() - started) * 1000,
    )


@router.get("/api/aiopen/mcp")
async def aiopen_mcp_get(request: Request, x_aiopen_key: AiOpenKeyHeader = None):
    """Streamable HTTP GET：无 SSE 推送时返回服务说明（Cursor 探测用）。"""
    decision = authorize_api_key(x_aiopen_key, directory_transport=True)
    if not decision.get("ok"):
        return _denied_response(decision)
    manifest = aiopen_manifest()
    return JSONResponse(
        {
            "success": True,
            "transport": "streamable-http",
            "mcp_endpoint": "/api/aiopen/mcp",
            "protocol_versions": list(MCP_PROTOCOL_VERSIONS),
            "server": manifest["name"],
            "tool_count": len(manifest["tools"]),
            "hint": "Send JSON-RPC via POST with Content-Type: application/json",
        },
        headers=_mcp_response_headers(request, MCP_DEFAULT_PROTOCOL_VERSION),
    )


def _directory_rpc_allowed(body: Any) -> bool:
    # No batches, resource reads, business tools, or future RPC extensions.
    return isinstance(body, dict) and body.get("method") in (
        "initialize", "notifications/initialized", "ping", "tools/list"
    )


@router.post("/api/aiopen/mcp")
async def aiopen_mcp(
    request: Request,
    x_aiopen_key: AiOpenKeyHeader = None,
    body: Any = Body(default=None),
):
    base_decision = authorize_api_key(x_aiopen_key, directory_transport=True)
    if not base_decision.get("ok"):
        return _denied_response(base_decision)
    if base_decision.get("directory_only") and not _directory_rpc_allowed(body):
        return _wrap_mcp_json(
            _jsonrpc_error(body.get("id") if isinstance(body, dict) else None, -32000,
                           "AIOPEN_SCOPE_DENIED: 临时口令仅允许单条目录查询或连接握手"),
            request,
            status_code=403,
            protocol_version=MCP_DEFAULT_PROTOCOL_VERSION,
        )
    params = body.get("params") if isinstance(body, dict) else {}
    protocol_version = _resolve_mcp_protocol_version(params if isinstance(params, dict) else {})
    is_initialize = isinstance(body, dict) and body.get("method") == "initialize"

    if isinstance(body, list):
        responses = []
        for item in body:
            if isinstance(item, dict):
                item_params = item.get("params") if isinstance(item.get("params"), dict) else {}
                if item.get("method") == "initialize":
                    protocol_version = _resolve_mcp_protocol_version(item_params)
                    is_initialize = True
                denied = _mcp_authorize(item, x_aiopen_key, request.app)
                if denied is not None:
                    responses.append(
                        _jsonrpc_error(
                            item.get("id"),
                            -32000,
                            f"{denied.get('code')}: {denied.get('message')}",
                        )
                    )
                    continue
                started = time.perf_counter()
                resp = await _handle_mcp_message(item, request.app, protocol_version)
                _record_mcp_call(x_aiopen_key, item, started, resp)
                if resp is not None:
                    responses.append(resp)
        if not responses:
            return _wrap_mcp_json(None, request, status_code=202, protocol_version=protocol_version)
        return _wrap_mcp_json(
            responses,
            request,
            protocol_version=protocol_version,
            new_session=is_initialize,
        )
    if not isinstance(body, dict):
        return _wrap_mcp_json(
            _jsonrpc_error(None, -32700, "parse error: body must be a JSON object"),
            request,
            status_code=400,
            protocol_version=protocol_version,
        )
    denied = _mcp_authorize(body, x_aiopen_key, request.app)
    if denied is not None:
        return _wrap_mcp_json(
            _jsonrpc_error(
                body.get("id"),
                -32000,
                f"{denied.get('code')}: {denied.get('message')}",
            ),
            request,
            status_code=_DENY_STATUS.get(str(denied.get("code")), 403),
            protocol_version=protocol_version,
        )
    started = time.perf_counter()
    resp = await _handle_mcp_message(body, request.app, protocol_version)
    _record_mcp_call(x_aiopen_key, body, started, resp)
    if resp is None:
        return _wrap_mcp_json(None, request, status_code=202, protocol_version=protocol_version)
    return _wrap_mcp_json(
        resp,
        request,
        protocol_version=protocol_version,
        new_session=is_initialize,
    )


# ---------------------------------------------------------------------------
# 系统地图（知）：目录 / 语义卡片 / 实体字典 / 覆盖度
# ---------------------------------------------------------------------------


def _catalog_denied(key: str | None) -> JSONResponse | None:
    decision = authorize_api_key(key)
    return None if decision.get("ok") else _denied_response(decision)


def _catalog_item(entry: dict[str, Any]) -> dict[str, Any]:
    path = str(entry.get("path") or "")
    return {
        **entry,
        "whitelisted": bool(entry.get("executable"))
        if entry.get("kind") == "capability"
        else is_path_whitelisted(path),
    }


@router.get("/api/aiopen/catalog/operations")
def aiopen_catalog_operations(
    request: Request,
    x_aiopen_key: AiOpenKeyHeader = None,
    q: str = Query(default=""),
    risk: str = Query(default=""),
    toolset: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    """运行时能力目录：支持关键字、风险与工具集过滤。"""
    denied = _catalog_denied(x_aiopen_key)
    if denied is not None:
        return denied
    from app.infrastructure.aiopen.principal_context import current_execution_context

    operations = list(get_catalog(request.app, current_execution_context()).get("operations") or [])
    keyword = str(q or "").strip().lower()
    if keyword:
        operations = [
            entry
            for entry in operations
            if keyword
            in f"{entry.get('operation_id')} {entry.get('path')} {entry.get('summary')}".lower()
        ]
    wanted_risk = str(risk or "").strip().lower()
    if wanted_risk:
        operations = [entry for entry in operations if entry.get("risk") == wanted_risk]
    wanted_toolset = str(toolset or "").strip().lower()
    if wanted_toolset:
        operations = [entry for entry in operations if entry.get("toolset") == wanted_toolset]
    total = len(operations)
    window = operations[offset : offset + limit]
    items = [_catalog_item(entry) for entry in window]
    return route_success(total=total, offset=offset, limit=limit, count=len(items), items=items)


@router.get("/api/aiopen/catalog/operations/{operation_id}")
def aiopen_catalog_operation(
    operation_id: str,
    request: Request,
    x_aiopen_key: AiOpenKeyHeader = None,
):
    """单个 operation 的完整语义卡片（含 overlay）。"""
    denied = _catalog_denied(x_aiopen_key)
    if denied is not None:
        return denied
    from app.infrastructure.aiopen.principal_context import current_execution_context

    entry = find_operation(get_catalog(request.app, current_execution_context()), operation_id)
    if entry is None:
        return route_failure(404, code="OPERATION_NOT_FOUND", message=operation_id)
    return route_success(operation=_catalog_item(entry))


@router.get("/api/aiopen/catalog/schema/{entity}")
def aiopen_catalog_schema(
    entity: str,
    request: Request,
    x_aiopen_key: AiOpenKeyHeader = None,
):
    """实体字段字典（来自应用 OpenAPI components.schemas）。"""
    denied = _catalog_denied(x_aiopen_key)
    if denied is not None:
        return denied
    payload = entity_schema(request.app, entity)
    if payload is None:
        return route_failure(404, code="ENTITY_NOT_FOUND", message=entity)
    return {"success": True, **payload}


@router.get("/api/aiopen/coverage")
def aiopen_coverage(request: Request, x_aiopen_key: AiOpenKeyHeader = None):
    """开放面覆盖度：规模、风险分布、语义覆盖率。"""
    denied = _catalog_denied(x_aiopen_key)
    if denied is not None:
        return denied
    return catalog_coverage(request.app)


# ---------------------------------------------------------------------------
# API Key 管理（面板）
# ---------------------------------------------------------------------------


@router.get("/api/aiopen/keys")
def aiopen_keys_list(_admin: Any = Depends(require_admin_user)):
    return route_success(keys=list_api_keys())


@router.post("/api/aiopen/keys")
def aiopen_keys_create(
    request: Request,
    body: dict = Body(default_factory=dict),
    _admin: Any = Depends(require_admin_user),
):
    raw_scopes = body.get("scopes")
    if isinstance(raw_scopes, str):
        scopes = [item.strip() for item in raw_scopes.split(",") if item.strip()]
    elif isinstance(raw_scopes, list):
        scopes = [str(item).strip() for item in raw_scopes if str(item).strip()]
    else:
        scopes = None
    expires_in_days = _positive_int(body.get("expires_in_days"))
    if scopes == ["tools/list"]:
        return JSONResponse({"success": False, "message": "请使用专用目录口令入口"}, status_code=400)
    expires_at = time.time() + expires_in_days * 86400 if expires_in_days else None
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    created = generate_api_key(
        str(body.get("label") or ""),
        principal=ScreenPrincipal.from_user(_admin),
        scopes=scopes,
        expires_at=expires_at,
        rate_limit_per_min=_positive_int(body.get("rate_limit_per_min")),
        daily_quota=_positive_int(body.get("daily_quota")),
        execution_context=request_runtime_context(request),
    )
    return _trace_aiopen_control_result(
        {"success": True, **created},
        route="/api/aiopen/keys",
        action="keys_create",
        body=body,
        user_id=str(getattr(_admin, "id", "") or ""),
    )


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


@router.get("/api/aiopen/usage")
def aiopen_usage(
    days: int = Query(default=7, ge=1, le=90),
    recent: int = Query(default=20, ge=1, le=200),
    _admin: Any = Depends(require_admin_user),
):
    """AaaS 控制面：近 N 天调用计量与最近调用明细。"""
    return route_success(summary=api_key_usage_summary(days), recent=api_key_usage_recent(recent))


@router.post("/api/aiopen/directory-keys")
def aiopen_directory_keys_create(
    request: Request, _admin: Any = Depends(require_admin_user)
):
    principal = ScreenPrincipal.from_user(_admin)
    if principal is None or not principal.principal_id or not principal.tenant_id:
        return JSONResponse({"success": False, "message": "目录口令所有者未确认"}, status_code=403)
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    created = generate_api_key(
        "临时只读工具目录",
        principal=principal,
        scopes=["tools/list"],
        expires_at=time.time() + 86400,
        rate_limit_per_min=5,
        daily_quota=5,
        execution_context=request_runtime_context(request),
    )
    return {"success": True, **created}


@router.delete("/api/aiopen/directory-keys")
def aiopen_directory_keys_revoke(_admin: Any = Depends(require_admin_user)):
    principal = ScreenPrincipal.from_user(_admin)
    if principal is None or not principal.principal_id or not principal.tenant_id:
        return JSONResponse({"success": False, "message": "目录口令所有者未确认"}, status_code=403)
    try:
        count = revoke_owned_directory_keys(principal)
    except OSError:
        return JSONResponse({"success": False, "message": "目录口令撤销尚未保存"}, status_code=503)
    return {"success": True, "revoked_count": count}


@router.delete("/api/aiopen/keys")
def aiopen_keys_revoke(
    body: dict = Body(default_factory=dict),
    _admin: Any = Depends(require_admin_user),
):
    key = str(body.get("key") or "").strip()
    if not key:
        return route_failure(400, message="key 不能为空")
    try:
        ok = revoke_api_key(key, principal=ScreenPrincipal.from_user(_admin))
    except OSError:
        result = _trace_aiopen_control_result(
            {
                "success": False,
                "revoked": False,
                "error_code": "key_revocation_unavailable",
                "message": "密钥撤销尚未保存，请重试并核对撤销结果",
            },
            route="/api/aiopen/keys",
            action="keys_revoke",
            body=body,
            user_id=str(getattr(_admin, "id", "") or ""),
        )
        return JSONResponse(result, status_code=503)
    return _trace_aiopen_control_result(
        {"success": ok, "revoked": ok},
        route="/api/aiopen/keys",
        action="keys_revoke",
        body=body,
        user_id=str(getattr(_admin, "id", "") or ""),
    )


# ---------------------------------------------------------------------------
# 控制台面板
# ---------------------------------------------------------------------------


class McpInputDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: StrictInt = Field(ge=0)
    active: StrictBool
    employee_id: str = Field(default="", max_length=128)


def _mcp_input_owner(request: Request):
    from app.application.tools.mcp.input_grants import live_input_owner
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    return live_input_owner(request_runtime_context(request))


def _input_management_denied(request: Request):
    from app.fastapi_routes.xcmax_admin_auth import require_live_market_admin_session

    if request.headers.get("X-AIOPEN-Key") is not None:
        return route_failure(403)
    return require_live_market_admin_session(request)


@router.get("/api/aiopen/input/status")
def aiopen_input_status(request: Request):
    """Current operator inventory and the authenticated owner's own fixed grant."""
    if (denied := _input_management_denied(request)) is not None:
        return denied
    from dataclasses import asdict

    from app.application.tools.mcp.input_grants import read_grant
    from app.application.tools.mcp.registry import input_status
    from app.db import HostSessionLocal
    from app.infrastructure.mcp.config import x_docs_input_proposal

    owner = _mcp_input_owner(request)
    grant = None
    if owner is not None:
        with HostSessionLocal() as db:
            grant = read_grant(db, owner)
    return JSONResponse(
        {**input_status(include_managed=bool(grant and grant.active)), "proposals": [x_docs_input_proposal()],
         "owner_grant": asdict(grant) if grant is not None else None},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/aiopen/input/x-docs/decision")
def aiopen_input_decision(body: McpInputDecision, request: Request):
    """Approve/revoke the fixed public documentation preset, never take a URL or secret."""
    if (denied := _input_management_denied(request)) is not None:
        return denied
    from dataclasses import asdict

    from app.application.tools.mcp.input_grants import (
        InputGrantConflict,
        employee_declares_input,
        write_grant,
    )
    from app.db import HostSessionLocal

    owner = _mcp_input_owner(request)
    if owner is None:
        return route_failure(403, message="需要当前管理端本人授权")
    if body.active and body.employee_id and not employee_declares_input(body.employee_id):
        return route_failure(403, message="员工未安装或其原能力声明未获准此文档工具")
    try:
        with HostSessionLocal() as db:
            grant = write_grant(
                db, owner, active=body.active, employee_id=body.employee_id,
                expected_revision=body.expected_revision,
            )
            if _mcp_input_owner(request) != owner:
                db.rollback()
                return route_failure(403)
            db.commit()
    except InputGrantConflict:
        return route_failure(409, message="授权已变化，请刷新")
    except ValueError:
        return route_failure(403, message="无效员工或授权范围")
    return JSONResponse({"success": True, "owner_grant": asdict(grant)}, headers={"Cache-Control": "no-store"})


@router.post("/api/aiopen/input/x-docs/test")
def aiopen_input_test(request: Request):
    """Discover only the fixed public preset (not other global operator commands)."""
    if (denied := _input_management_denied(request)) is not None:
        return denied
    from app.application.tools.mcp.input_grants import managed_config, read_grant
    from app.db import HostSessionLocal
    from app.infrastructure.mcp.client import list_tools
    from app.infrastructure.mcp.config import mcp_enabled

    owner = _mcp_input_owner(request)
    if owner is None or not mcp_enabled():
        return route_failure(403)
    with HostSessionLocal() as db:
        grant = read_grant(db, owner)
    if not grant.active:
        return route_failure(403)
    config = managed_config()
    if config is None:
        return route_failure(503)
    found = list_tools(config)
    with HostSessionLocal() as db:
        if _mcp_input_owner(request) != owner or read_grant(db, owner) != grant or not mcp_enabled():
            return route_failure(403)
    allowed = sorted({item.name for item in found if item.name in config.read_only_tools and item.read_only is True})
    return JSONResponse(
        {"success": bool(allowed), "tools": allowed, "operation": "discovery_only"},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/aiopen/panel")
def aiopen_panel(request: Request, _admin: Any = Depends(require_admin_user)):
    whitelist = AIOPEN_STATE.get("whitelist", {})
    base = str(request.base_url).rstrip("/")
    manifest = aiopen_manifest()
    return route_success(
        wechat_open=bool(AIOPEN_STATE.get("wechat_open", False)),
        openclaw_base=str(AIOPEN_STATE.get("openclaw_base", "http://127.0.0.1:28789")),
        remote_control_enabled=bool(AIOPEN_STATE.get("remote_control_enabled", False)),
        routes=[{"path": p, "enabled": bool(e)} for p, e in whitelist.items()],
        screen_sessions=aiopen_cursor_hub.sessions_info(),
        recent_commands=aiopen_cursor_hub.recent_commands(30),
        keys=list_api_keys(),
        mcp={
            "tool_count": len(manifest["tools"]),
            "endpoint": f"{base}/api/aiopen/mcp",
            "install_url": f"{base}/api/aiopen/install",
        },
    )


@router.post("/api/aiopen/whitelist")
def aiopen_whitelist(
    body: dict = Body(default_factory=dict),
    _admin: Any = Depends(require_admin_user),
):
    path = str(body.get("path") or "").strip()
    enabled = bool(body.get("enabled", False))
    if not path:
        return route_failure(400, message="path 不能为空")
    AIOPEN_STATE.setdefault("whitelist", {})[path] = enabled
    return _trace_aiopen_control_result(
        {"success": True, "path": path, "enabled": enabled},
        route="/api/aiopen/whitelist",
        action="whitelist_update",
        body=body,
        user_id=str(getattr(_admin, "id", "") or ""),
    )


@router.post("/api/aiopen/whitelist/seed")
def aiopen_whitelist_seed(
    body: dict = Body(default_factory=dict),
    _admin: Any = Depends(require_admin_user),
):
    """更新侧栏资源展示范围；业务执行权限仍取自能力契约。"""
    enable = bool(body.get("enabled", True)) if "enabled" in body else True
    merge = bool(body.get("merge", True))
    payload = seed_capability_whitelist(enable=enable, merge=merge)
    return _trace_aiopen_control_result(
        payload,
        route="/api/aiopen/whitelist/seed",
        action="whitelist_seed",
        body=body,
        user_id=str(getattr(_admin, "id", "") or ""),
    )


@router.post("/api/aiopen/loop/verify")
async def aiopen_loop_verify(
    request: Request,
    body: dict = Body(default_factory=dict),
    x_aiopen_key: AiOpenKeyHeader = None,
):
    """全调用闭环自检（等同 MCP capability_loop 工具）。"""
    return await aiopen_invoke(
        request,
        x_aiopen_key,
        {"tool": "capability_loop", "args": body if isinstance(body, dict) else {}},
    )


@router.post("/api/aiopen/config")
def aiopen_config(
    body: dict = Body(default_factory=dict),
    _admin: Any = Depends(require_admin_user),
):
    updates: dict[str, Any] = {}
    if "base_url" in body:
        base_url = str(body.get("base_url") or "").strip().rstrip("/")
        if not base_url:
            return route_failure(400, message="base_url 不能为空")
        updates["openclaw_base"] = base_url
    if "wechat_open" in body:
        if type(body["wechat_open"]) is not bool:
            return route_failure(400, message="wechat_open 必须是布尔值")
        updates["wechat_open"] = body["wechat_open"]
    if not updates:
        return route_failure(400, message="需要 base_url 或 wechat_open")
    AIOPEN_STATE.update(updates)
    return _trace_aiopen_control_result(
        {"success": True, **updates},
        route="/api/aiopen/config",
        action="openclaw_config_update",
        body=body,
        user_id=str(getattr(_admin, "id", "") or ""),
    )


@router.post("/api/aiopen/control")
def aiopen_control(
    body: dict = Body(default_factory=dict),
    _admin: Any = Depends(require_admin_user),
):
    enabled = bool(body.get("enabled", False))
    AIOPEN_STATE["remote_control_enabled"] = enabled
    return _trace_aiopen_control_result(
        {"success": True, "remote_control_enabled": enabled},
        route="/api/aiopen/control",
        action="remote_control_update",
        body=body,
        user_id=str(getattr(_admin, "id", "") or ""),
    )


@router.post("/api/aiopen/openclaw/chat")
def aiopen_openclaw_chat(
    body: dict = Body(default_factory=dict),
    x_aiopen_key: AiOpenKeyHeader = None,
):
    return retired_openclaw_chat_response(x_aiopen_key, body)


# ---------------------------------------------------------------------------
# 虚拟光标 screen 端 WebSocket
# ---------------------------------------------------------------------------


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _hostname(raw: str) -> str:
    value = str(raw or "").strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0].lstrip("[")
    return value.split(":", 1)[0]


def _trusted_screen_origin(ws: WebSocket) -> bool:
    """Reject cross-site WebSocket hijacking; cross-origin UIs require an explicit allowlist."""
    raw_origin = str(ws.headers.get("origin") or "").strip()
    if not raw_origin:
        return False
    try:
        parsed = urlsplit(raw_origin)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            return False
        normalized = raw_origin.rstrip("/").lower()
        host = str(ws.headers.get("host") or "").strip().lower()
        request_scheme = str(ws.url.scheme or "").lower()
        origin_scheme = {"ws": "http", "wss": "https"}.get(request_scheme, request_scheme)
        if parsed.scheme.lower() == origin_scheme and parsed.netloc.lower() == host:
            return True
        # 本地开发时浏览器在 42423、后端在 42422（或经 vite 代理改变 Host），
        # 端口不同但同属回环地址；这仍是同一台机器，放行不会扩大跨站风险。
        if parsed.scheme.lower() == origin_scheme:
            origin_host = str(parsed.hostname or "").strip("[]").lower()
            request_host = _hostname(host)
            if origin_host in _LOOPBACK_HOSTS and request_host in _LOOPBACK_HOSTS:
                return True
        allowed = {
            origin.strip().rstrip("/").lower()
            for origin in os.environ.get("XCAGI_AIOPEN_WS_ALLOWED_ORIGINS", "").split(",")
            if origin.strip()
        }
        return normalized in allowed
    except ValueError:
        return False


@router.websocket("/api/aiopen/ws")
async def aiopen_screen_ws(ws: WebSocket):
    # WebSocket bypasses HTTP-only LAN and CSRF middleware; authenticate *before* accepting.
    if not _trusted_screen_origin(ws):
        await ws.close(code=1008)
        return
    try:
        user = resolve_session_user(ws)
    except RECOVERABLE_ERRORS:
        user = None
    if user is None or not getattr(user, "is_active", True):
        await ws.close(code=1008)
        return

    # The server, not the browser/query string, owns the session identifier.
    session_id = "screen_" + secrets.token_hex(16)
    label = str(ws.query_params.get("label") or "").strip()[:100]
    await ws.accept()
    await aiopen_cursor_hub.connect(
        session_id,
        ws,
        meta={
            "label": label or "XCAGI 前端",
            "principal_id": str(getattr(user, "id", "")),
            "tenant_id": getattr(user, "tenant_id", None),
        },
    )
    try:
        await ws.send_json({"type": "hello", "session_id": session_id})
        while True:
            raw = await ws.receive_text()
            handled = aiopen_cursor_hub.handle_client_message(raw, session_id=session_id)
            if not handled:
                logger.debug("aiopen ws ignored unmatched message")
    except WebSocketDisconnect as err:
        logger.info(
            "aiopen screen ws closed session=%s code=%s", session_id, getattr(err, "code", "")
        )
    except RECOVERABLE_ERRORS:
        logger.exception("aiopen screen ws error session=%s", session_id)
    finally:
        await aiopen_cursor_hub.disconnect(session_id)
