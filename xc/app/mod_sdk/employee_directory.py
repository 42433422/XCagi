"""统一员工目录（智能对话 / 员工工作台 / 信息形象共用同一口径）。

缺省口径：本机已安装 employee_pack 中 ``runtime_ok`` 且不属于宿主管理岗
（现役编制及宿主专用工具）的员工。平台管理员可显式纳入管理岗。任何界面需要“可用员工”时都应读这里，
避免对话、工作台、通讯录各自筛选导致名单不一致。

展示类调用方可传 ``include_prompt_only=True``，把只有系统提示词、没有本地
Python 运行时的员工（如导入的对话型专家）一并纳入目录；执行类调用方保持
默认值，只拿 runnable 员工。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.application.employee_runtime.config_v2_adapter import _mapping, _text
from app.application.employee_runtime.loader import EmployeeDirectoryUnavailable, candidate_pack_ids
from app.application.employee_runtime.loader import (
    read_installed_pack_records as list_installed_pack_records,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _roster_areas() -> tuple[dict[str, str], dict[str, str]]:
    from app.mod_sdk.duty_roster import load_duty_roster_document

    labels, members = {}, {}
    try:
        areas = _mapping(load_duty_roster_document(), "areas")
    except RECOVERABLE_ERRORS:
        return labels, members
    for key, block in areas.items():
        if not isinstance(block, dict):
            continue
        if label := _text(block.get("label")):
            labels[str(key)] = label
        if isinstance(ids := block.get("ids"), list):
            for employee in ids:
                members.setdefault(str(employee).strip(), str(key))
    return labels, members


def _employee_fields(pack_id, manifest, identity, areas):
    labels, members = areas
    area = _text(identity.get("area")) or members.get(pack_id, "")
    label = _text(_mapping(manifest, "employee").get("label")) or _text(identity.get("name"))
    return {
        "pack_id": pack_id,
        "label": label or _text(manifest.get("name")) or pack_id,
        "description": (_text(manifest.get("description")) or _text(identity.get("description")))[:240],
        "area": area,
        "department": labels.get(area, ""),
    }


def _management_skills(records: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    from app.mod_sdk.duty_roster import load_duty_roster_document

    result: dict[str, list[dict[str, str]]] = {}
    for skill, owner in load_duty_roster_document().get("management_skill_owners", {}).items():
        root = records.get(owner, {}).get("pack_dir")
        if not root:
            continue
        try:
            contract = json.loads(
                (Path(root) / "management_skills" / skill / "contract.json").read_text(
                    encoding="utf-8"
                )
            )
            label = contract["name"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        result.setdefault(owner, []).append({"id": skill, "label": label})
    return result


def _display_runtime_kind(handlers: list[str], *, prompt_only: bool) -> str:
    """Classify the declared handlers, not the presence of Python files."""
    kinds = {kind for kind in handlers if kind in {"agent", "direct_python"}}
    if len(kinds) == 2:
        return "mixed"
    if kinds:
        return kinds.pop()
    return "prompt_only" if prompt_only else "unknown"


def build_employee_directory(
    include_prompt_only: bool = False,
    *,
    include_admin: bool = False,
    include_management: bool = False,
) -> list[dict[str, Any]]:
    """返回统一员工目录（已排序）。

    ``include_prompt_only`` 仅给展示层使用：没有 direct_python 运行时、但显式
    声明了系统提示词的员工以 ``prompt_only=True`` 纳入目录。
    ``include_admin`` 只由验证过平台管理员的请求适配层开启；默认仍排除宿主管理岗。
    ``include_management`` 供随后执行账号授权检查的统一能力目录使用。
    """
    from app.mod_sdk.duty_roster import all_planned_duty_employee_ids
    from app.mod_sdk.employee_specialized_tools_employee_map import EMPLOYEE_TOOLS
    from app.mod_sdk.employee_ssot import load_enterprise_employees, normalize_enterprise_layer_id
    from app.mod_sdk.employee_tool_registry import build_employee_tools_status

    try:
        status = build_employee_tools_status()
    except OSError as exc:
        raise EmployeeDirectoryUnavailable("员工工具目录读取失败") from exc
    rows = _mapping(status).get("employee_pack_tools")
    if (
        not isinstance(rows, list) or status.get("success") is False or status.get("ok") is False
        or any(status.get(key, len(rows)) != len(rows) for key in ("installed_employee_pack_count", "registered_tool_count"))
        or any(not _text(_mapping(row).get("pack_id")) for row in rows)
    ):
        raise EmployeeDirectoryUnavailable("员工目录缺少有效回执")
    tools = {str(row["pack_id"]): row for row in rows}
    records = {str(row["pack_id"]): row for row in list_installed_pack_records() if _mapping(row).get("pack_id")}
    management = all_planned_duty_employee_ids()
    skills = _management_skills(records) if management and include_admin else {}
    areas = _roster_areas()
    enterprise_roster = load_enterprise_employees()

    employees: list[dict[str, Any]] = []
    for pack_id, tool in tools.items():
        if not (include_admin or include_management) and any(
            candidate in management or EMPLOYEE_TOOLS.get(candidate)
            for candidate in candidate_pack_ids(pack_id)
        ):
            continue
        manifest = _mapping(records, pack_id, "manifest")
        runtime_ok = bool(tool.get("runtime_ok"))
        handlers = list(tool.get("handlers") or [])
        prompt_only = (
            include_prompt_only
            and not runtime_ok
            and "direct_python" not in handlers
            and _text(_mapping(manifest, "employee_config_v2", "cognition", "agent").get("system_prompt")) != ""
        )
        if not runtime_ok and not prompt_only:
            continue
        identity = _mapping(manifest, "employee_config_v2", "identity")
        employees.append(
            {
                **_employee_fields(pack_id, manifest, identity, areas),
                "enterprise_layer": (
                    normalize_enterprise_layer_id(manifest.get("enterprise_layer"))
                    or normalize_enterprise_layer_id(identity.get("enterprise_layer"))
                    or enterprise_roster.get(pack_id, {}).get("enterprise_layer", "")
                ),
                "runtime_ok": runtime_ok,
                "prompt_only": prompt_only,
                "runtime_kind": _display_runtime_kind(
                    handlers if manifest else [], prompt_only=prompt_only
                ),
                "handlers": handlers,
                **(
                    {"management_employee": True, "management_skills": skills.get(pack_id, [])}
                    if include_admin and pack_id in management
                    else {}
                ),
            }
        )
    employees.sort(key=lambda row: (row["label"], row["pack_id"]))
    return employees


def company_duty_directory(
    context: dict[str, Any],
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Project release-owned duty packs only for the current verified platform actor.

    These are not marketplace-installed tenant assets. Do not register them as
    global discovery roots or cache this request-scoped authorization.
    """
    from app.application.employee_runtime import loader
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        _bound_actor,
        employee_admin,
    )
    from app.mod_sdk.duty_roster import all_planned_duty_employee_ids

    try:
        if not employee_admin(context, _bound_actor(context)):
            return {}
    except AgentModAuthorizationError:
        return {}
    packs: dict[str, dict[str, Any]] = {}
    for employee_id in sorted(all_planned_duty_employee_ids()):
        try:
            pack = loader.company_duty_pack(employee_id, context)
            if not pack:
                continue
            manifest, pack_dir = pack["manifest"], Path(pack["pack_dir"])
            handlers = loader.manifest_actions_handlers(manifest)
            if (
                not loader.pack_has_direct_python_runtime(pack_dir)
                or not loader.verify_direct_python_pack_trust(pack_dir, context=context)[0]
            ):
                continue
            if handlers == ["direct_python"]:
                direct = (
                    loader.parse_employee_config_v2(manifest)
                    .get("actions", {})
                    .get("direct_python")
                    or {}
                )
                module = direct.get("module")
                if not isinstance(module, str) or not module.isidentifier():
                    continue
                entry = pack_dir / "backend" / "employees" / f"{module}.py"
                if entry.resolve() != entry or not entry.is_file():
                    continue
            packs[employee_id] = pack
        except RECOVERABLE_ERRORS:
            continue
    skills = _management_skills(packs)
    areas = _roster_areas()
    rows = {}
    for employee_id, pack in packs.items():
        manifest = pack["manifest"]
        identity = _mapping(manifest, "employee_config_v2", "identity")
        handlers = loader.manifest_actions_handlers(manifest)
        rows[employee_id] = (
            pack,
            {
                **_employee_fields(employee_id, manifest, identity, areas),
                "enterprise_layer": "",
                "runtime_ok": True,
                "prompt_only": False,
                "runtime_kind": _display_runtime_kind(handlers, prompt_only=False),
                "handlers": handlers,
                "management_employee": True,
                "management_skills": skills.get(employee_id, []),
                "source": "company_duty_builtin",
            },
        )
    try:
        if not employee_admin(context, _bound_actor(context)):
            return {}
    except AgentModAuthorizationError:
        return {}
    return rows


def employee_directory_admin(request: Any, user: Any) -> bool:
    from app.application.admin_control.duty_dispatch import platform_employee_actor
    from app.application.agent_orchestrator.runtime_context import request_runtime_context
    from app.infrastructure.auth.tenant_context import is_platform_admin

    if getattr(user, "tenant_id", None) is None:
        return is_platform_admin(user)
    if getattr(user, "tier", None) != "admin":
        return False
    context = request_runtime_context(request)
    return str(context.get("user_id")) == str(user.id) and platform_employee_actor(
        context, interactive=True
    )


def visible_employee_directory(request: Any, *, include_admin: bool) -> list[dict[str, Any]]:
    """复用 Mod 已有签名、账号归属与私有授权检查，不把全局员工包推定为租户资产。"""
    from fastapi import HTTPException

    from app.mod_sdk.runtime_frontend import visible_mod_rows

    try:
        records = list_installed_pack_records()
        directory = build_employee_directory(include_prompt_only=True, include_admin=include_admin)
    except EmployeeDirectoryUnavailable as exc:
        raise HTTPException(503, "员工目录读取失败，无法确认人数") from exc
    manifests = [
        {**record["manifest"], "id": record["pack_id"]}
        for record in records
        if record.get("pack_id") and isinstance(record.get("manifest"), dict)
    ]
    allowed = {str(row["id"]) for row in visible_mod_rows(request, manifests)}
    rows = {row["pack_id"]: row for row in directory if row["pack_id"] in allowed}
    if include_admin:
        from app.application.agent_orchestrator.runtime_context import request_runtime_context
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

        try:
            for employee_id, (_, row) in company_duty_directory(
                request_runtime_context(request)
            ).items():
                rows[employee_id] = row
        except AgentModAuthorizationError:
            pass
    return sorted(rows.values(), key=lambda row: (row["label"], row["pack_id"]))


def employee_ssot_for_request(request: Any, *, include_admin: bool) -> dict[str, Any]:
    from app.mod_sdk.employee_ssot import derive_employee_ssot
    from app.mod_sdk.super_employee_market import market_only_enabled, visible_super_employee_ids

    employees = visible_employee_directory(request, include_admin=include_admin)
    super_ids = visible_super_employee_ids(request) if include_admin else frozenset()
    payload = derive_employee_ssot(
        installed_ids={row["pack_id"] for row in employees}, super_ids=super_ids
    )
    payload["super_employee_market_only"] = market_only_enabled()
    payload["super_employee_ids"] = sorted(super_ids)
    return scope_employee_ssot(payload, employees, include_admin=include_admin)


def scope_employee_ssot(
    payload: dict[str, Any], employees: list[dict[str, Any]], *, include_admin: bool
) -> dict[str, Any]:
    """请求只投影同一可见目录；保留组织定义，执行权限仍由员工运行时校验。"""
    from app.mod_sdk.employee_ssot_contacts import (
        SUPER_EMPLOYEE_CONTACT_ORDER,
        _employee_contact_record,
    )
    from app.mod_sdk.super_employee_market import market_only_enabled

    super_ids = set(SUPER_EMPLOYEE_CONTACT_ORDER)
    if market_only_enabled():
        verified_super = super_ids.intersection(payload.get("super_employee_ids") or ()) if include_admin else set()
        employees = [row for row in employees if row["pack_id"] not in super_ids]
        super_ids = verified_super
    allowed = {row["pack_id"] for row in employees}
    contact_ids = allowed | (super_ids if include_admin else set())
    payload["scope"] = "platform" if include_admin else "tenant"
    if not include_admin:
        payload["admin"] = {
            "departments": [],
            "planned_employee_ids": [],
            "on_duty_employee_ids": [],
        }
    enterprise = payload["enterprise"]
    for layer in enterprise["layers"]:
        for key in ("employees", "listed", "unlisted"):
            layer[key] = [row for row in layer[key] if row["id"] in allowed]
        layer["count"] = len(layer["employees"])
    for key in ("listed_employee_ids", "unlisted_employee_ids"):
        enterprise[key] = [eid for eid in enterprise[key] if eid in allowed]
    payload["contacts"] = [row for row in payload["contacts"] if row["employee_id"] in contact_ids]
    for key in ("employee_labels", "employee_descriptions"):
        payload[key] = {eid: value for eid, value in payload[key].items() if eid in allowed}
    contacts = {row["employee_id"]: row for row in payload["contacts"]}
    for row in employees:
        eid = row["pack_id"]
        payload["employee_labels"][eid] = row["label"]
        payload["employee_descriptions"][eid] = row["description"]
        if eid not in contacts:
            contacts[eid] = _employee_contact_record(
                eid,
                display_name=row["label"],
                department=row["enterprise_layer"] or row["area"],
                source="installed",
                installed=True,
                description=row["description"],
            )
            payload["contacts"].append(contacts[eid])
        # 安装不等于可执行，prompt-only 员工只允许对话。
        contacts[eid]["runnable"] = contacts[eid]["online"] = bool(row["runtime_ok"])
    return payload


__all__ = [
    "build_employee_directory",
    "visible_employee_directory",
    "scope_employee_ssot",
    "employee_ssot_for_request",
]
