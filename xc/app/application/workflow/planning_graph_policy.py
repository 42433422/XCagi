"""Registry visibility, graph decoration and required-parameter validation."""

from __future__ import annotations

from typing import Any

from xcagi_core import (
    bind_plan_questions,
    deferred_plan_fields,
    plan_question_index,
    workflow_policy,
)

from app.application import desktop_consent
from app.application.workflow.clarification_node import build_clarify_node, needs_clarification
from app.application.workflow.tool_profile import RETIRED_PLANNER_TOOLS
from app.application.workflow.workflow_types import (
    PlanGraph,
    RiskLevel,
    validate_plan_graph,
)
from app.utils.deployment import env_flag


def filter_registry_for_profile(
    tool_registry: dict[str, Any], profile: str, *, actor: dict[str, Any] | None = None
) -> dict[str, Any]:
    """
    - normal：剔除 pro_only 工具与动作（普通界面走槽位/共享工具）。
    - pro_default：剔除 normal_only 工具与动作（全专业链路不暴露纯普通槽位工具）。
    """
    filtered: dict[str, Any] = {}
    for tool_id, spec in tool_registry.items():
        if not isinstance(spec, dict) or tool_id in RETIRED_PLANNER_TOOLS:
            continue
        tool_av = str(spec.get("availability") or "shared").strip().lower()
        if profile == "normal" and tool_av == "pro_only":
            continue
        if profile == "pro_default" and tool_av == "normal_only":
            continue
        actions = spec.get("actions") or {}
        if not isinstance(actions, dict):
            continue
        kept_actions: dict[str, Any] = {}
        for aname, ameta in actions.items():
            if not isinstance(ameta, dict):
                continue
            if (
                tool_id == "desktop_automation"
                and aname in {"computer_observe", "computer_execute"}
                and not env_flag("XCAGI_COMPUTER_USE_ENABLED")
                and not desktop_consent.allows(actor or {})
            ):
                continue
            av = str(ameta.get("availability") or "shared").strip().lower()
            if profile == "normal" and av == "pro_only":
                continue
            if profile == "pro_default" and av == "normal_only":
                continue
            kept_actions[aname] = ameta
        if not kept_actions:
            continue
        new_spec = dict(spec)
        new_spec["actions"] = kept_actions
        filtered[tool_id] = new_spec
    return filtered


def apply_clarification(
    plan: PlanGraph,
    tool_registry: dict[str, Any],
    *,
    user_message: str = "",
    context: dict[str, Any] | None = None,
) -> PlanGraph:
    """确定性反问规则：节点存在关键参数缺失或多候选歧义时，在图首部插入 clarify 节点。

    复用 ``clarification_node.needs_clarification`` 检测，并用 ``build_clarify_node``
    生成反问节点，其 ``branches`` 依据用户确认结果路由回原操作节点。
    """
    items = needs_clarification(plan, tool_registry, context)
    from .clarification_node import detect_erp_clarification

    items = list(items) + detect_erp_clarification(plan, user_message=user_message, context=context)
    if not items:
        return plan
    inserted = [
        build_clarify_node(
            item["question"], ambient={"target_node_id": item["node_id"], "clarification": item}
        )
        for item in bind_plan_questions(plan.nodes, items)
    ]
    if inserted:
        plan.nodes[:0] = reversed(inserted)
        if validate_plan_graph(plan) is not None:
            del plan.nodes[:len(inserted)]
    return plan


def effective_execution_policy(
    tool_id: str,
    action: str,
    params: dict[str, Any],
    *,
    risk: object,
    idempotent: bool,
    approval_required: bool = False,
) -> tuple[RiskLevel, bool]:
    """Use the same host policy before publication, resume and actual dispatch."""
    return workflow_policy(
        tool_id, action, params, risk, bool(idempotent), bool(approval_required), employee_policy
    )


def bound_execution_policy(
    node: Any, spec: Any, approval_required: bool, *, dispatch: bool = False
) -> tuple[RiskLevel, bool]:
    """Bind the current tool contract to the original node, including revised plans."""
    risk = spec.risk
    if dispatch and risk not in {"low", "medium", "high"}:
        risk = "high"
    return effective_execution_policy(
        node.tool_id, node.action, node.params or {}, risk=risk,
        idempotent=spec.idempotent, approval_required=approval_required,
    )


def employee_policy(params: dict[str, Any]) -> tuple[str, bool] | None:
    """Read live, host-verified overrides only when the kernel requests them."""
    from app.application.agent_orchestrator.verification_development import (
        development_execution_policy,
    )
    from app.application.agent_orchestrator.verification_workbook import trusted_workbook_reader

    return development_execution_policy(params) or (("low", True) if trusted_workbook_reader(params) else None)


def validate_required_params(
    plan: PlanGraph, tool_registry: dict[str, Any], *, unavailable_action: str = ""
) -> str | None:
    """Preflight every node against the current registry before graph execution."""
    error, deferred = plan_question_index(plan.nodes or [])
    if error:
        return error
    for node in plan.nodes or []:
        if node.tool_id in RETIRED_PLANNER_TOOLS:
            return f"节点 {node.node_id} 使用已停用工具 {node.tool_id}，请通过 ELT 预演与执行导入"
        if node.tool_id == "clarify" and node.action == "ask":
            if not str((node.params or {}).get("question") or "").strip():
                return f"澄清节点 {node.node_id} 缺少 question"
            node.risk, node.idempotent = "low", True
            continue
        tool_spec = (tool_registry or {}).get(str(node.tool_id) or "")
        actions = (tool_spec.get("actions") or {}) if isinstance(tool_spec, dict) else None
        action_meta = actions.get(str(node.action) or "") if isinstance(actions, dict) else None
        if not isinstance(action_meta, dict):
            if unavailable_action:
                return f"{unavailable_action}：{node.tool_id}.{node.action}"
            if not isinstance(tool_spec, dict):
                return f"节点 {node.node_id} 使用未授权工具: {node.tool_id}"
            if not isinstance(actions, dict):
                return f"工具 {node.tool_id} 没有可用动作"
            return f"节点 {node.node_id} 使用未授权动作: {node.tool_id}.{node.action}"
        node.risk, node.idempotent = effective_execution_policy(
            node.tool_id,
            node.action,
            node.params or {},
            risk=action_meta.get("risk") or "high",
            idempotent=action_meta.get("idempotent") is True,
            approval_required=node.node_id
            in (plan.metadata.get("approval_required_node_ids") or []),
        )
        from app.application.agent_orchestrator.tool_spec import (
            get_tool_action_spec,
            validate_tool_call,
        )

        required_params = action_meta.get("required_params")
        params = node.params or {}
        details = deferred.get(node.node_id)
        allowed_missing = deferred_plan_fields(details) if details else set()
        # Reuse one native contract only within this node. Recheck dynamic providers
        # and actions that can be redirected by the payload at validation time.
        dynamic = str(node.tool_id).startswith(("mcp__", "mod__"))
        spec = get_tool_action_spec(node.tool_id, node.action) if dynamic or "input_schema" not in action_meta else None
        schema = action_meta.get("input_schema", spec.input_schema if spec else None) or {}
        allowed_missing.update(
            key
            for key in ("user_id", "tenant_id")
            if key in (schema.get("required") or []) and params.get(key) in (None, "")
        )
        from app.application.agent_orchestrator.param_references import (
            host_reference_params,
            validate_plan_references,
        )

        sources = set(node.depends_on or [])
        reference_error = validate_plan_references(
            host_reference_params(node.tool_id, node.action, params)[0], sources
        )
        if reference_error:
            return f"节点 {node.node_id} 参数预检失败：{reference_error}"
        for key in required_params if isinstance(required_params, list) else ():
            if key not in params or params.get(key) is None or str(params.get(key)).strip() == "":
                if str(key) in allowed_missing:
                    continue
                return f"节点 {node.node_id} 缺少 required_params: {key}"
        validation = validate_tool_call(
            node.tool_id,
            node.action,
            params,
            resolved_spec=None if dynamic or not isinstance(params, dict) or "action" in params else spec,
            allow_references_from=sources,
            allow_missing_fields=allowed_missing,
        )
        if not validation.ok:
            return f"节点 {node.node_id} 未通过工具参数预检：{validation.message}"
    return None
