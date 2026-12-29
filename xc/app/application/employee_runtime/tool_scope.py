"""员工能力声明只收窄当前账号的权威能力目录，不注册独立工具契约。"""

from __future__ import annotations

from typing import Any

from xcagi_core import employee_default_tools, employee_tool_intersection


def __getattr__(name: str):
    if name == "WRITE_TOOLS":
        from resources.config.risk_actions_loader import list_write_tools

        return list_write_tools()
    if name == "CODE_WRITE_TOOLS":
        from resources.config.risk_actions_loader import list_code_write_tools

        return list_code_write_tools()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _explicit_allowlist(config: dict[str, Any], manifest: dict[str, Any]) -> list[str] | None:
    actions = _as_dict(config.get("actions"))
    agent = _as_dict(actions.get("agent"))
    v2 = _as_dict(manifest.get("employee_config_v2"))
    layers = []
    for layer in (config, actions, agent, v2, manifest):
        if "tools" in layer:
            tools = layer["tools"]
            if not isinstance(tools, list):
                return []
            layers.append([name for name in tools if isinstance(name, str)])
    return employee_tool_intersection(layers)


def _capability_text(manifest: dict[str, Any], config: dict[str, Any]) -> str:
    def descriptions(rows, *keys):
        for row in rows or ():
            if isinstance(row, dict):
                yield from (str(row.get(key) or "") for key in keys)
            else:
                yield str(row)

    emp = _as_dict(manifest.get("employee"))
    cog = _as_dict(config.get("cognition"))
    role = _as_dict(_as_dict(cog.get("agent")).get("role"))
    identity = _as_dict(config.get("identity"))
    parts = list(descriptions(emp.get("capabilities"), "label", "description"))
    parts.extend(map(str, role.get("expertise") or ()))
    parts.extend(descriptions(cog.get("skills"), "name", "brief"))
    parts.extend(descriptions([identity], "domain", "area", "description", "name"))
    parts.append(str(manifest.get("description") or ""))
    return " ".join(p for p in parts if p).lower()


def is_read_only(manifest: dict[str, Any], config: dict[str, Any]) -> bool:
    agent = _as_dict(_as_dict(config.get("actions")).get("agent"))
    v2 = _as_dict(manifest.get("employee_config_v2"))
    policies = agent.get("workspace"), config.get("workspace_policy"), v2.get("workspace_policy")
    return any(_as_dict(policy).get("read_only") for policy in policies)


def _employee_scope(manifest: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    allow = _explicit_allowlist(config, manifest)
    if allow is None:
        allow = employee_default_tools(_capability_text(manifest, config))
    return {"allowed_tools": allow, "read_only": is_read_only(manifest, config), "exclude_tools": {"employee"}}


def resolve_employee_tools(
    employee_id: str,
    manifest: dict[str, Any],
    config: dict[str, Any],
    runtime_context: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    from app.application.tools.workflow import get_workflow_tool_registry

    return get_workflow_tool_registry(runtime_context, **_employee_scope(manifest, config))


def resolve_employee_chat_tools(
    employee_id: str,
    manifest: dict[str, Any],
    config: dict[str, Any],
    runtime_context: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Interactive chat gets only tools explicitly declared by the pack, read-only."""
    allow = _explicit_allowlist(config, manifest)
    if not allow:
        return []
    from app.application.tools.workflow import get_workflow_tool_registry

    return get_workflow_tool_registry(
        runtime_context, allowed_tools=allow, read_only=True, exclude_tools={"employee"}
    )


def catalog_action_names(registry, manifest, config) -> list[str]:
    from app.application.tools.registered_capabilities import scoped_registry

    visible = scoped_registry(registry, **_employee_scope(manifest, config))
    return sorted(f"{tool}.{action}" for tool, spec in visible.items() for action in spec["actions"])


def employee_tool_names(
    employee_id: str,
    manifest: dict[str, Any],
    config: dict[str, Any],
    runtime_context: dict[str, Any] | None = None,
) -> list[str]:
    from app.application.capability_catalog import workflow_registry

    return catalog_action_names(workflow_registry(dict(runtime_context or {})), manifest, config)


__all__ = [
    "employee_tool_names",
    "is_read_only",
    "resolve_employee_chat_tools",
    "resolve_employee_tools",
]


def platform_dispatch(employee_id: str, context: dict[str, Any]) -> bool:
    """A management role and the current platform binding are both required."""
    from app.application.admin_control.duty_dispatch import (
        management_dispatch_target,
        platform_employee_actor,
    )

    return management_dispatch_target(employee_id) and platform_employee_actor(context)


def store_employee_denial(
    employee_ids: list[str], payload: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any] | None:
    """The storefront edition of a management skill uses its own live entitlement."""
    from app.mod_sdk.duty_roster import is_retired_duty_employee_id

    product_ids = (str(name or "").strip().lower().replace("_", "-") for name in employee_ids)
    store_id = next(
        (
            name
            for name in product_ids
            if name.startswith("store-")
            and is_retired_duty_employee_id(name.removeprefix("store-"))
        ),
        None,
    )
    if store_id is None:
        return None
    if (
        str(payload.get("handler") or "").strip().lower() == "specialized"
        or "assignments" in payload
    ):
        return {
            "success": False,
            "error_code": "employee_host_admin_required",
            "error": "商店员工只执行本商品声明的技能",
        }

    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

    try:
        _bound_actor(context, required_mod_ids=(store_id,))
        active_mod = context["_actor_authorization"].get("mod_id")
        if active_mod and active_mod != store_id:
            raise AgentModAuthorizationError("任务绑定了其他商品")
    except AgentModAuthorizationError:
        return {
            "success": False,
            "error_code": "employee_store_entitlement_required",
            "error": "需要当前登录账号对该商店员工的有效授权",
        }
    return None


def host_employee_denial(
    employee_ids: list[str], payload: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any] | None:
    """Customer execution grants do not grant host-side management tools."""
    if denial := store_employee_denial(employee_ids, payload, context):
        return denial
    if "_actor_authorization" not in context:
        return None
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
    from app.mod_sdk.employee_specialized_tools_employee_map import EMPLOYEE_TOOLS

    try:
        actor = _bound_actor(context)
        from app.infrastructure.auth.agent_mod_scope import employee_admin

        if employee_admin(context, actor):
            return None
    except AgentModAuthorizationError:
        return {
            "success": False,
            "error_code": "tool_identity_required",
            "error": "员工身份授权无效",
        }
    from app.application.admin_control.cron_authority import scoped_occurrence

    if employee_ids and scoped_occurrence(employee_ids[0], context, payload=payload):
        return None
    if str(payload.get("handler") or "").strip() == "specialized" or any(
        EMPLOYEE_TOOLS.get(name) for name in employee_ids
    ):
        return {
            "success": False,
            "error_code": "employee_host_admin_required",
            "error": "宿主管理员工和专用工具需要平台管理员权限",
        }
    return None
