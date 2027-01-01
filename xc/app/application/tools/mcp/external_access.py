"""小X 可见的外部 MCP 服务入口：查看服务目录并申请最小只读授权。

目录由内置已审核预设与本机运营配置的外部 MCP 服务（``mcp_servers.json``）通用汇总；
授权仍写入既有 ``input_grants``（按账号与 service_id 隔离的 SQL 授权），发现与调用仍走
``registry``（仅暴露本地声明且服务端确认为只读的工具）。本模块只做薄封装，不接受请求
传入的 URL、命令、密钥或授权字段，也不在回执中回显端点地址或凭据。
"""

from __future__ import annotations

from typing import Any

from app.application.tools.mcp import input_grants
from app.domain.shared_services import service_failure, service_success
from app.infrastructure.mcp.config import (
    load_server_catalog_metadata,
    load_server_configs,
    mcp_enabled,
    x_docs_input_proposal,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

_DEFAULT_DOCUMENTATION = "https://modelcontextprotocol.io/"
_TOOL_PURPOSES = {
    "search_x": "搜索 X 官方开发文档知识库",
    "query_docs_filesystem_x": "在只读虚拟文档文件系统中检索或读取 X 官方文档页面",
}
_BOUNDARY_NOTES = (
    "X 官方文档检索（docs.x.com/mcp，公开只读）与 X 帖子搜索（api.x.com/mcp）是两个服务；"
    "帖子搜索需要单独的应用授权并可能计费，本入口未开通该服务。",
    "企业微信机器人或内部通讯录只覆盖企业内部协作，不等于外部客户联系权限；"
    "本入口不提供客户联系、消息外发或付费调用。",
    "外部 MCP 的接入地址与密钥只能由管理员写入本机运营配置（如 mcp_servers.json 或 "
    "XCAGI_MCP_SERVERS_FILE 指向的文件），本入口不接收也不回显 URL 或密钥；"
    "写入只读授权不等于已完成外部连接或读到真实数据，必须以真实工具回执为准。",
)


def _builtin_services() -> list[dict[str, Any]]:
    proposal = x_docs_input_proposal()
    read_only = tuple(proposal["config"].get("read_only_tools") or ())
    return [{
        "service_id": proposal["id"],
        "title": "X 官方开发文档",
        "provider": "X",
        "documentation": proposal["documentation"],
        "scope": "public_documentation_read_only",
        "paid_calls": proposal["paid_calls"],
        "account_access": proposal["account_access"],
        "requires_owner_approval": proposal["requires_owner_binding"],
        "read_only_tools": [
            {"name": name, "read_only": True, "purpose": _TOOL_PURPOSES.get(name, "")}
            for name in read_only
        ],
        "endpoint_configured": True,
        "tool_id": input_grants.TOOL_ID,
        "origin": "builtin_preset",
        "description": "",
        "keywords": [],
    }]


def _operator_services() -> list[dict[str, Any]]:
    from app.application.tools.mcp.registry import tool_id_for

    metadata = load_server_catalog_metadata()
    services: list[dict[str, Any]] = []
    for config in load_server_configs():
        if not input_grants.operator_service_allowed(config.name):
            continue
        tool_id = tool_id_for(config.name)
        if tool_id == input_grants.TOOL_ID:
            continue
        meta = metadata.get(config.name) or {}
        names: list[str] = []
        for name in config.read_only_tools:
            if config.allowed_tools is not None and name not in config.allowed_tools:
                continue
            if name not in names:
                names.append(name)
        services.append({
            "service_id": input_grants.server_service_id(config.name),
            "title": meta.get("title") or config.name,
            "provider": meta.get("provider") or "operator_config",
            "documentation": meta.get("documentation") or _DEFAULT_DOCUMENTATION,
            "scope": "operator_configured_read_only",
            "paid_calls": False,
            "account_access": True,
            "requires_owner_approval": True,
            "read_only_tools": [
                {"name": name, "read_only": True, "purpose": ""} for name in names
            ],
            "endpoint_configured": bool(config.url or config.command),
            "tool_id": tool_id,
            "origin": "operator_config",
            "description": meta.get("description") or "",
            "keywords": list(meta.get("keywords") or []),
        })
    return services


def _services() -> list[dict[str, Any]]:
    return [*_builtin_services(), *_operator_services()]


def _grant_states(
    context: dict[str, Any] | None, services: list[dict[str, Any]],
) -> tuple[Any, dict[str, bool]]:
    owner = input_grants.live_input_owner(context or {})
    if owner is None:
        return None, {}
    from app.db import HostSessionLocal

    states: dict[str, bool] = {}
    try:
        with HostSessionLocal() as db:
            for service in services:
                grant = input_grants.read_grant(db, owner, preset=service["service_id"])
                states[service["service_id"]] = bool(grant.active and grant.employee_id == "")
    except RECOVERABLE_ERRORS:
        return owner, {}
    return owner, states


def _directory_query(params: dict[str, Any] | None) -> str:
    return str((params or {}).get("query") or "").strip()[:80]


def valid_directory_observation(params: dict[str, Any] | None, data: object) -> bool:
    """A complete directory read is valid even when the target service is absent."""
    if not isinstance(data, dict):
        return False
    if data.get("source") != "external_mcp_directory":
        return False
    if data.get("directory_read_ok") is not True or data.get("connection_attempted") is not False:
        return False
    if type(data.get("mcp_enabled")) is not bool or type(data.get("owner_bound")) is not bool:
        return False
    services = data.get("services")
    if not isinstance(services, list):
        return False
    service_ids: list[str] = []
    for item in services:
        if not isinstance(item, dict):
            return False
        service_id, title, documentation = (
            item.get("service_id"), item.get("title"), item.get("documentation"),
        )
        if not all(isinstance(value, str) and value for value in (service_id, title, documentation)):
            return False
        if not documentation.startswith(("http://", "https://")):
            return False
        if type(item.get("authorized")) is not bool:
            return False
        tools = item.get("read_only_tools")
        if not isinstance(tools, list):
            return False
        if any(
            not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]
            for tool in tools
        ):
            return False
        service_ids.append(service_id)
    if len(set(service_ids)) != len(service_ids):
        return False
    query = _directory_query(params)
    if data.get("query") != query:
        return False
    matched = data.get("matched_service_ids")
    if not isinstance(matched, list) or any(item not in service_ids for item in matched):
        return False
    expected_present = bool(matched) if query else None
    if data.get("target_present") is not expected_present:
        return False
    notes = data.get("notes")
    if not isinstance(notes, list) or not all(isinstance(note, str) for note in notes):
        return False
    next_step = data.get("next_step")
    return isinstance(next_step, str) and bool(next_step.strip())


def _next_step(
    services: list[dict[str, Any]],
    matched_ids: list[str],
    query: str,
    owner: Any,
) -> str:
    missing_target = bool(query and not matched_ids)
    if missing_target:
        return (
            f"目录读取成功，但已审核目录未收录与「{query}」匹配的服务；这不属于读取失败，"
            "也不表示企业服务拒绝了连接。请继续原任务：用 internet_search 查阅该服务官方资料，"
            "确认官方 MCP 接入方式、最小只读权限和管理员凭据要求；缺少联网工具、接入入口或授权时"
            "分别说明卡点。若官方支持标准 MCP，可由管理员把接入地址与只读工具白名单配置到本机 "
            "MCP 运营配置（mcp_servers.json）后重新核对目录；禁止把查到资料或提交申请说成已经接通。"
        )
    if query and matched_ids:
        matched = [s for s in services if s["service_id"] in set(matched_ids)]
        missing_endpoint = [s for s in matched if not s.get("endpoint_configured", True)]
        ready = [s for s in matched if s["authorized"] and s.get("endpoint_configured", True)]
        pending = [
            s for s in matched
            if not s["authorized"] and s.get("endpoint_configured", True) and s["read_only_tools"]
        ]
        parts: list[str] = []
        if missing_endpoint:
            parts.append(
                "部分目标服务缺少本机端点配置；请管理员先在本机 MCP 运营配置中补齐接入配置，"
                "本入口不接收请求传入的 URL 或密钥。"
            )
        no_tools = [
            s for s in matched
            if not s["authorized"] and s.get("endpoint_configured", True) and not s["read_only_tools"]
        ]
        if no_tools:
            parts.append(
                "部分目标服务未在本机配置中声明只读工具（read_only_tools），暂不可申请；"
                "需管理员先在本地配置明确最小只读工具范围。"
            )
        if ready:
            parts.append(
                f"已获授权服务（{'、'.join(s['tool_id'] for s in ready)}）：使用 capability_search "
                "检索其只读工具，再用 execute_action 调用；必须以真实工具返回结果确认读取成功，"
                "授权本身不等于已连通。"
            )
        if pending:
            if owner is not None:
                ids = "、".join(s["service_id"] for s in pending)
                parts.append(
                    f"目标服务已在本机配置且可授只读权限，但当前账号尚未授权：调用 external_mcp.request，"
                    f"service_id 原样填目录返回的 service_id（可选值：{ids}）并说明原因；获批后原任务继续。"
                )
            else:
                parts.append(
                    "当前会话不是可申请授权的管理账号本人；请由当前管理账号本人对目标服务发起最小只读申请。"
                )
        return "".join(parts)
    authorized_tools = [s["tool_id"] for s in services if s["authorized"]]
    if owner is None:
        return "当前会话不是可申请授权的管理账号本人；请由当前管理账号本人发起最小只读申请。"
    if authorized_tools:
        return (
            f"已获授权服务：使用 capability_search 检索 {'、'.join(authorized_tools)} 的只读工具，"
            "再用 execute_action 调用并核对真实返回结果；其他已收录服务可通过 external_mcp.request "
            "传入对应 service_id 申请最小只读授权。"
        )
    return (
        "尚未授权。仅在任务确需外部服务时调用 external_mcp.request，service_id 填目录中目标服务的 "
        "service_id（原样传入 external_mcp.list 返回的 service_id）并说明原因；获批后原任务继续，"
        "并以真实工具回执确认结果。"
    )


def list_external_mcp(
    context: dict[str, Any] | None, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """List reviewed and operator-configured MCP services with this owner's grant state."""
    base_services = _services()
    owner, grants = _grant_states(context, base_services)
    services = [
        {**service, "authorized": bool(grants.get(service["service_id"], False))}
        for service in base_services
    ]
    query = _directory_query(params)
    needle = query.casefold()
    matched_ids = [
        service["service_id"] for service in services
        if query and needle in " ".join([
            str(service.get("service_id") or ""),
            str(service.get("title") or ""),
            str(service.get("provider") or ""),
            str(service.get("description") or ""),
            " ".join(service.get("keywords") or []),
        ]).casefold()
    ]
    target_present = bool(matched_ids) if query else None
    missing_target = bool(query and not matched_ids)
    authorized_tool_ids = [s["tool_id"] for s in services if s["authorized"]]
    message = (
        "已读取外部 MCP 服务目录与当前账号授权状态；本次未发起外部连接。"
        + (f"目录读取成功，但未收录「{query}」；请按 next_step 继续查阅官方资料并说明接入条件。" if missing_target else "")
    )
    return service_success(
        message=message,
        data={
            "source": "external_mcp_directory",
            "directory_read_ok": True,
            "connection_attempted": False,
            "connection_status": "not_attempted",
            "mcp_enabled": mcp_enabled(),
            "owner_bound": owner is not None,
            "services": services,
            "authorized_tool_id": input_grants.TOOL_ID if grants.get(input_grants.PRESET) else "",
            "authorized_tool_ids": authorized_tool_ids,
            "query": query,
            "matched_service_ids": matched_ids,
            "target_present": target_present,
            "notes": list(_BOUNDARY_NOTES),
            "next_step": _next_step(services, matched_ids, query, owner),
        },
    )


def request_external_mcp(
    params: dict[str, Any], context: dict[str, Any] | None
) -> dict[str, Any]:
    """Persist the minimal read-only grant for the current owner's own account."""
    if not mcp_enabled():
        return service_failure(
            error_code="external_mcp_disabled",
            message="外部 MCP 接入当前已停用，未提交连接申请。",
            retryable=False,
        )
    service_id = str(params.get("service_id") or "").strip()
    service = next((item for item in _services() if item["service_id"] == service_id), None)
    if service is None:
        return service_failure(
            error_code="external_mcp_service_unknown",
            message="未知的外部 MCP 服务，请先调用 external_mcp.list 查看可申请服务。",
            retryable=False,
        )
    if not service.get("endpoint_configured", True):
        return service_failure(
            error_code="external_mcp_endpoint_missing",
            message="该服务尚未在本机 MCP 运营配置中配置接入端点，未写入授权。请由管理员在本机配置文件中补齐接入配置后再申请，无需重复提交 request。",
            retryable=False,
            data={
                "service_id": service_id,
                "authorized": False,
                "endpoint_configured": False,
                "connection_attempted": False,
            },
        )
    tools = [item["name"] for item in service["read_only_tools"]]
    if not tools:
        return service_failure(
            error_code="external_mcp_no_read_only_tools",
            message="该服务未在本机 MCP 运营配置中声明可审核的只读工具（read_only_tools），未写入授权。请管理员先在本地配置明确最小只读范围。",
            retryable=False,
            data={"service_id": service_id, "authorized": False, "connection_attempted": False},
        )
    owner = input_grants.live_input_owner(context or {})
    if owner is None:
        return service_failure(
            error_code="external_mcp_owner_required",
            message="需要当前管理账号本人授权；未提交连接申请。",
            retryable=False,
        )
    from app.db import HostSessionLocal

    try:
        with HostSessionLocal() as db:
            grant = input_grants.read_grant(db, owner, preset=service_id)
            if not (grant.active and grant.employee_id == ""):
                grant = input_grants.write_grant(
                    db, owner, expected_revision=grant.revision, active=True,
                    employee_id="", preset=service_id,
                )
                db.commit()
    except input_grants.InputGrantConflict:
        return service_failure(
            error_code="external_mcp_grant_conflict",
            message="授权状态已变化，请重新 external_mcp.list 后再提交申请。",
            retryable=True,
        )
    except (ValueError, TypeError, *RECOVERABLE_ERRORS):
        return service_failure(
            error_code="external_mcp_grant_failed",
            message="外部 MCP 只读授权未能保存，请稍后重试。",
            retryable=True,
        )
    try:
        from app.application.agent_orchestrator.tool_spec import invalidate_tool_specs_cache

        invalidate_tool_specs_cache()
    except RECOVERABLE_ERRORS:
        pass
    tool_id = service["tool_id"]
    return service_success(
        message=(
            "已为当前账号开通该外部 MCP 服务的最小只读授权（本次未发起外部连接，授权成功不等于已读取到数据）。"
            f"请继续原任务：用 capability_search 检索 {tool_id} 的只读工具并按契约调用，以真实工具回执确认结果。"
        ),
        data={
            "service_id": service_id,
            "authorized": True,
            "revision": grant.revision,
            "tool_id": tool_id,
            "read_only_tools": tools,
            "connection_attempted": False,
            "connection_status": "not_attempted",
        },
    )


def approval_summary(params: dict[str, Any] | None) -> str:
    """Review text for the owner before the minimal read-only grant is written."""
    service_id = str((params or {}).get("service_id") or "").strip()
    service = next((item for item in _services() if item["service_id"] == service_id), None)
    if service is None:
        return "申请外部 MCP 只读授权"
    tools = "、".join(item["name"] for item in service["read_only_tools"])
    if service["scope"] == "public_documentation_read_only":
        return f"申请外部 MCP 只读授权：{service['title']}（{tools}；仅公开文档只读）"
    return f"申请外部 MCP 只读授权：{service['title']}（{tools}；仅开放已声明只读动作，不含消息外发、写入或客户联系）"


def execute_external_mcp(
    action: str, params: dict[str, Any] | None, runtime_context: dict[str, Any] | None
) -> dict[str, Any]:
    if action == "list":
        return list_external_mcp(runtime_context, dict(params or {}))
    if action == "request":
        return request_external_mcp(dict(params or {}), runtime_context)
    return service_failure(
        error_code="external_mcp_action_unknown",
        message="不支持的外部 MCP 操作",
        retryable=False,
    )
