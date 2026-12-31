"""小X 可见的外部 MCP 服务入口：查看已审核服务并申请最小只读授权。

连接与授权仍由既有 ``input_grants``（按账号保存的 SQL 授权）和 ``registry``
（MCP 发现与调用）管理；本模块只做能力目录里的薄封装，不接受请求传入的
URL、命令、密钥或授权字段。
"""

from __future__ import annotations

from typing import Any

from app.application.tools.mcp import input_grants
from app.domain.shared_services import service_failure, service_success
from app.infrastructure.mcp.config import mcp_enabled, x_docs_input_proposal
from app.utils.operational_errors import RECOVERABLE_ERRORS

_TOOL_PURPOSES = {
    "search_x": "搜索 X 官方开发文档知识库",
    "query_docs_filesystem_x": "在只读虚拟文档文件系统中检索或读取 X 官方文档页面",
}
_BOUNDARY_NOTES = (
    "X 官方文档检索（docs.x.com/mcp，公开只读）与 X 帖子搜索（api.x.com/mcp）是两个服务；"
    "帖子搜索需要单独的应用授权并可能计费，本入口未开通该服务。",
    "企业微信机器人或内部通讯录只覆盖企业内部协作，不等于外部客户联系权限；"
    "本入口不提供客户联系、消息外发或付费调用。",
)


def _services() -> list[dict[str, Any]]:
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
    }]


def _grant_state(context: dict[str, Any] | None) -> tuple[Any, bool]:
    owner = input_grants.live_input_owner(context or {})
    if owner is None:
        return None, False
    from app.db import HostSessionLocal

    try:
        with HostSessionLocal() as db:
            grant = input_grants.read_grant(db, owner)
            return owner, bool(grant.active and grant.employee_id == "")
    except RECOVERABLE_ERRORS:
        return owner, False


def list_external_mcp(context: dict[str, Any] | None) -> dict[str, Any]:
    """List reviewed external MCP services and this account's read-only grant state."""
    owner, active = _grant_state(context)
    services = [
        {**service, "authorized": bool(active and service["service_id"] == input_grants.PRESET)}
        for service in _services()
    ]
    if active:
        next_step = (
            f"已获授权：使用 capability_search 检索 {input_grants.TOOL_ID} 的只读工具，"
            "再用 execute_action 调用并继续原任务。"
        )
    elif owner is not None:
        next_step = (
            "尚未授权。仅在任务确需外部公开文档时调用 external_mcp.request，"
            "service_id 填 x-docs 并说明原因；获批后原任务会自动继续。"
        )
    else:
        next_step = "当前会话不是可申请授权的管理账号本人；请由当前管理账号本人发起最小只读申请。"
    return service_success(
        message="已读取外部 MCP 服务目录与当前账号授权状态；本次未发起外部连接。",
        data={
            "mcp_enabled": mcp_enabled(),
            "owner_bound": owner is not None,
            "services": services,
            "authorized_tool_id": input_grants.TOOL_ID if active else "",
            "notes": list(_BOUNDARY_NOTES),
            "next_step": next_step,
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
            grant = input_grants.read_grant(db, owner)
            if not (grant.active and grant.employee_id == ""):
                grant = input_grants.write_grant(
                    db, owner, expected_revision=grant.revision, active=True, employee_id="",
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
    tools = [item["name"] for item in service["read_only_tools"]]
    return service_success(
        message=(
            "已开通该外部 MCP 服务的公开只读授权。请继续原任务："
            f"用 capability_search 检索 {input_grants.TOOL_ID} 的只读工具并按契约调用。"
        ),
        data={
            "service_id": service_id,
            "authorized": True,
            "revision": grant.revision,
            "tool_id": input_grants.TOOL_ID,
            "read_only_tools": tools,
        },
    )


def approval_summary(params: dict[str, Any] | None) -> str:
    """Review text for the owner before the minimal read-only grant is written."""
    service_id = str((params or {}).get("service_id") or "").strip()
    service = next((item for item in _services() if item["service_id"] == service_id), None)
    if service is None:
        return "申请外部 MCP 只读授权"
    tools = "、".join(item["name"] for item in service["read_only_tools"])
    return f"申请外部 MCP 只读授权：{service['title']}（{tools}；仅公开文档只读）"


def execute_external_mcp(
    action: str, params: dict[str, Any] | None, runtime_context: dict[str, Any] | None
) -> dict[str, Any]:
    if action == "list":
        return list_external_mcp(runtime_context)
    if action == "request":
        return request_external_mcp(dict(params or {}), runtime_context)
    return service_failure(
        error_code="external_mcp_action_unknown",
        message="不支持的外部 MCP 操作",
        retryable=False,
    )
