"""Project a native management employee's real material request; no screen grant.

Platform owners are tenantless. Never construct a ScreenPrincipal or customer
tenant on their behalf. This view is a pending internal request only.
"""
from __future__ import annotations

from typing import Any, Callable

from app.application.admin_control.duty_dispatch import (
    platform_employee_actor,
    reserved_employee_child,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest


def project_platform_material_request(
    parent: Any, context: dict, read_run: Callable[[str], Any],
) -> dict | None:
    inputs = parent.metadata.get("_xiaox_input_data")
    selected = inputs.get("employee_call") if isinstance(inputs, dict) else None
    original = parent.metadata.get("runtime_context") or {}
    if not isinstance(selected, dict) or not isinstance(selected.get("input"), dict) or not isinstance(original, dict):
        return None
    if (
        parent.intent != "xiaox.runtime"
        or selected.get("employee_id") != "site-content-editor"
        or (selected.get("input") or {}).get("action") != "prepare_daily_marketing"
        or parent.metadata.get("management_dispatch_sha256") != canonical_digest(selected)
        or parent.user_id != str(context.get("user_id") or "")
        or context.get("tenant_id") or original.get("tenant_id")
        or context.get("_actor_authorization") != original.get("_actor_authorization")
        or not platform_employee_actor(context)
    ):
        return None
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    for row in calls.values() if isinstance(calls, dict) else ():
        if (
            not isinstance(row, dict) or not row.get("child_run_id")
            or (row.get("tool_id"), row.get("action"), row.get("params"))
            != ("employee", "execute", selected)
        ):
            continue
        child = read_run(row["child_run_id"])
        if (
            child is None or child.run_id != row["child_run_id"]
            or child.user_id != parent.user_id
            or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != parent.run_id
            or not reserved_employee_child(child, parent)
            or child.status != "completed" or len(child.steps) != 1 or len(child.tool_calls) != 1
        ):
            continue
        call, step = child.tool_calls[0], child.steps[0]
        if (
            call.status != "completed" or step.status != "completed"
            or call.step_id != step.step_id or call.params != selected or step.params != selected
            or (call.tool_id, call.action) != ("employee", "execute")
        ):
            continue
        output = call.output or {}
        if not isinstance(output, dict):
            continue
        data = output.get("data") or {}
        if not isinstance(data, dict):
            continue
        result = data.get("result") or {}
        if not isinstance(result, dict):
            continue
        items = result.get("outputs") or []
        if not (
            output.get("success") is True and output.get("employee_id") == "site-content-editor"
            and data.get("success") is True and data.get("employee_id") == "site-content-editor"
            and result.get("task") == selected["task"] and result.get("handlers") == ["direct_python"]
            and isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
            and items[0].get("handler") == "direct_python" and items[0].get("ok") is True
        ):
            continue
        fact = items[0].get("output") or {}
        if not isinstance(fact, dict):
            continue
        moments = fact.get("wechat_moments") or {}
        if not isinstance(moments, dict):
            continue
        handoff = moments.get("capture_handoff") or {}
        if not isinstance(handoff, dict):
            continue
        if not (
            fact.get("ok") is True and fact.get("read_only") is True and fact.get("side_effects") == []
            and moments.get("publication") == "not_published" and moments.get("image_count") == 2
            and isinstance(moments.get("caption"), str) and moments["caption"]
            and handoff.get("requester") == "site-content-editor"
            and handoff.get("recipient") == "management_main_agent"
        ):
            continue
        return {
            "status": "awaiting_authorized_company_demo_scope",
            "parent_run_id": parent.run_id,
            "source_employee_run_id": child.run_id,
            "caption": moments["caption"],
            "requested_materials": [
                "公司自有合成演示样表输入",
                "同一合成演示的真实完成结果与耗时",
            ],
            "materials": [],
            "required": [
                "公司自有合成演示的明确授权来源与两个限定页面/区域",
                "正式同意该素材交给当前平台Owner，保留原任务及真实PNG回执",
                "禁止客户资料、内部凭据、全屏扫描或借用租户身份",
            ],
            "dispatched": False,
            "publication": "not_published",
        }
    return None
