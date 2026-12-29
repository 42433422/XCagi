"""Child contracts at the existing AgentRun boundary, without an execution loop.

The model proposes work. Host identity, ToolSpec, the original parent goal and
SQL admission supply its executable boundary. This module grants no authority.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import xcagi_core

from app.application.agent_orchestrator import task_context, task_models
from app.domain.task_lifecycle import agent_runtime_contract as goals
from app.domain.task_lifecycle import budget as costs
from app.domain.task_lifecycle.subtask_contract import (
    SubtaskContract,
    SubtaskContractError,
    freeze_contract,
    validate_contract,
    validate_contract_input,
)

CONTRACT_KEY = "subtask_contract"
_NATIVE_PENDING = frozenset({"queued", "running", "waiting_approval", "waiting_input"})


def _workspace(run: Any) -> dict[str, str]:
    context = run.metadata.get("runtime_context") or {}
    normalized = task_context.build_task_context(run, context)
    return {
        "workspace_id": str(normalized.get("workspace_id") or normalized["task_id"]),
        "path": str(normalized.get("workspace_path") or context.get("workspace_root") or ""),
        "isolation": str(normalized.get("isolation") or "business_workspace"),
    }


def parent_goal_digest(parent: Any) -> str:
    original = parent.metadata.get("runtime_goal_contract")
    goal = goals.validate_goal_contract(original) if original else goals.build_goal_contract(parent)
    # A frozen goal is not a seal over an arbitrary replacement run message.
    if goal["request"]["text"] != parent.message:
        raise SubtaskContractError("parent_goal_changed", "父任务原始目标已改变")
    answers = goals.goal_answers(parent)
    digest = goal["digest"]
    return goals.canonical_digest({"goal": digest, "answers": answers}) if answers else digest


def contract_allowed_actions(run: Any, proposed: list[str] | None) -> list[str] | None:
    """Restore a current employee catalogue inside the frozen original ceiling."""
    saved = run.metadata.get(CONTRACT_KEY)
    if saved is None:
        return proposed
    contract = validate_contract(saved)
    if proposed is not None and not set(contract.allowed_actions).issubset(proposed):
        raise SubtaskContractError("subtask_capability_missing", "原子任务所需能力已不可用")
    scope = xcagi_core.subtask_actions([], contract.required_capabilities, [], contract.allowed_actions)
    if scope is None:
        raise SubtaskContractError("subtask_capability_missing", "原合同所需能力不在冻结权限内")
    return scope[0]


def _scope(run: Any) -> tuple[str, str, str]:
    return str(run.user_id), task_models.tenant_id_of_run(run), task_models.mod_id_of_run(run)


def platform_management_child(run: Any, parent: Any) -> bool:
    from app.application.admin_control.duty_dispatch import reserved_employee_child
    from app.application.super_employee.engineering_action import matches_reserved_engineering_child

    return matches_reserved_engineering_child(run, parent) or reserved_employee_child(run, parent)


def _parent(run: Any, read_run: Callable[[str], Any]) -> Any:
    context = run.metadata.get("runtime_context") or {}
    parent = read_run(str(context.get("parent_run_id") or ""))
    if (
        parent is None
        or parent.run_id == run.run_id
        or _scope(parent) != _scope(run)
        or not run.user_id
        or (not task_models.tenant_id_of_run(run) and not platform_management_child(run, parent))
    ):
        raise SubtaskContractError("subtask_parent_unavailable", "子任务缺少同一授权范围的原父任务")
    return parent


def _plan_input(run: Any) -> dict[str, Any]:
    if run.metadata.get("runtime_type") == "xiaox":
        return {
            "objective": run.message,
            "input": copy.deepcopy(run.metadata.get("_xiaox_input_data")),
        }
    history = (run.metadata.get("plan_revision") or {}).get("history") or []
    plan = (history[0].get("plan") if history else None) or run.metadata.get("plan") or {}
    return {
        "plan_id": plan.get("plan_id"),
        "nodes": copy.deepcopy(plan.get("nodes") or []),
        "assignments": copy.deepcopy(
            (plan.get("metadata") or {}).get("assignment_contracts") or {}
        ),
    }


def _input_matches(run: Any, contract: SubtaskContract) -> bool:
    # _plan_input already detaches the live graph. Strip only execution-time
    # annotations from the two private copies before resolving deferred inputs.
    current = _plan_input(run)
    original = copy.deepcopy(contract.input_data)
    for payload in (current, original):
        nodes = payload.get("nodes") if isinstance(payload, dict) else None
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, dict):
                    node.pop("idempotent", None)
                    node.pop("risk", None)
    if current == original:
        return True
    if run.metadata.get("runtime_type") == "xiaox" or not isinstance(original, dict):
        return False
    from app.application.agent_orchestrator import param_references as refs
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    outputs = {
        step.node_id: verified_step_output(run, step)
        for step in run.steps
        if step.status == "completed"
    }
    nodes = current.get("nodes") or []
    if len(nodes) != len(original.get("nodes") or []):
        return False
    for expected, actual in zip(original["nodes"], nodes, strict=True):
        if expected.get("params") == actual.get("params"):
            continue
        tool, action = expected["tool_id"], expected["action"]
        spec = get_tool_action_spec(tool, action)
        raw, deferred = refs.host_reference_params(tool, action, expected["params"])
        errors: list[str] = []
        resolved = refs.resolve_references(raw, outputs, errors, spec.input_schema if spec else None)
        if errors:
            return False
        expected["params"] = refs.apply_reference_values(resolved, deferred)
    return bool(original == current)


def _required_object(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "required": list(fields), "properties": fields}


def _actions_and_output(run: Any) -> tuple[list[str] | None, dict[str, Any]]:
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    if run.metadata.get("runtime_type") == "xiaox":
        result = _required_object(ok={"const": True}, output={"type": "string"})
        return run.metadata.get("runtime_allowed_actions"), _required_object(xiaox_result=result)
    from app.application.agent_orchestrator.run_models import active_plan_steps

    actions = []
    properties = {}
    # Superseded nodes stay on the ledger; the output contract follows the active graph.
    for step in active_plan_steps(run):
        if step.status == "skipped":
            continue
        if (step.tool_id, step.action) == ("clarify", "ask"):
            # The host checks the owner's clarification receipt outside AgentToolExecutor.
            properties[step.node_id] = _required_object(answer_confirmed={"const": True})
            continue
        spec = get_tool_action_spec(step.tool_id, step.action)
        if spec is None:
            raise SubtaskContractError("subtask_capability_missing", "子任务工具能力未登记")
        actions.append(f"{step.tool_id}.{step.action}")
        properties[step.node_id] = copy.deepcopy(spec.output_schema)
    outputs = _required_object(**properties)
    outputs["additionalProperties"] = False
    return actions, _required_object(node_outputs=outputs)


def _delegated_recovery_reads(parent: Any, run: Any, task_id: str) -> set[str]:
    """Use the parent's original delegated read scope for an issued action."""
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    context = run.metadata.get("runtime_context") or {}
    goal_node_id = context.get("goal_node_id")
    if len(run.steps) != 1 or context.get("source") != "xiaox_runtime" or not goal_node_id:
        return set()
    step = run.steps[0]
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    for call in calls.values():
        if (
            call.get("child_task_id") != task_id
            or call.get("goal_node_id") != goal_node_id
            or (call.get("tool_id"), call.get("action"), call.get("params"))
            != (step.tool_id, step.action, step.params)
        ):
            continue
        return {
            action
            for action in call.get("narrowed_allowed_actions") or []
            if (spec := get_tool_action_spec(*action.split(".", 1))) is not None
            and spec.read_only
            and spec.idempotent
            and spec.risk == "low"
        }
    return set()


def _parent_deadline(parent: Any) -> str | None:
    contract = parent.metadata.get(CONTRACT_KEY)
    if contract:
        return validate_contract(contract).deadline
    metadata = parent.metadata.get("xiaox_runtime") or {}
    value = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return datetime.fromtimestamp(value, UTC).isoformat()
    return None


def recorded_budget_units(record: dict[str, Any], key: str) -> int:
    units = costs.parse_cost_units(record.get(key, 0))
    if units is None:
        raise SubtaskContractError("subtask_budget_unknown", f"原任务费用字段 {key} 尚待核对")
    return units


def unaccounted_child_budget(parent: Any, read_run: Callable[[str], Any]) -> int:
    """Project child commitments not already present in the original budget ledger.

    Native receipts settle child cost into the parent's used/reserved counters.
    Their aliases must never charge it twice. Other children keep their original
    envelope until an independently known terminal outcome releases it.
    """
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation

    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    aliases: dict[str, list] = {}
    for row in calls.values():
        if isinstance(key := row.get("child_task_id"), str):
            aliases.setdefault(key, []).append(row)

    def bounded() -> bool:
        context = parent.metadata.get("runtime_context") or {}
        return costs.extract_ai_cost_budget_units(parent.metadata, context) is not None

    total = 0
    for child_id in parent.metadata.get("child_results") or {}:
        child = read_run(child_id)
        if child is None or not child.metadata.get(CONTRACT_KEY):
            raise SubtaskContractError("subtask_budget_unknown", "原子任务预算缺少可核对回执")
        contract = validate_contract(child.metadata[CONTRACT_KEY])
        commitment = xcagi_core.child_commitment(
            child,
            recorded_budget_units(child.metadata, "ai_cost_units_total"),
            contract.budget.cost_units,
            aliases.get(contract.task_id, []),
            requires_retry_reconciliation,
            bounded,
            recorded_budget_units,
        )
        if commitment is None:
            raise SubtaskContractError("subtask_budget_unknown", "在途子任务没有明确预算上限")
        total += commitment
    return total


def reservation_aliases(parent: Any, task_id: str) -> list[dict[str, Any]]:
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    return [row for row in calls.values() if row.get("child_task_id") == task_id]


def allocated_child_budget(parent: Any, reader: Callable[[], Callable[[str], Any]]) -> int:
    """Read a fresh child snapshot only after validating both parent counters."""
    return (
        recorded_budget_units(parent.metadata, "ai_cost_units_total")
        + recorded_budget_units(parent.metadata, "reserved_cost_units")
        + unaccounted_child_budget(parent, reader())
    )


def validate_run_contract_output(run: Any, output: Any | None = None) -> None:
    """Validate the original frozen contract against the active graph's official schema."""
    from app.domain.task_lifecycle.subtask_contract import validate_contract_output

    contract = run.metadata.get(CONTRACT_KEY)
    if not contract:
        raise SubtaskContractError("contract_missing", "原子任务缺少冻结合同")
    revised = (run.metadata.get("plan_revision") or {}).get("version")
    schema = _actions_and_output(run)[1] if revised else None
    if output is None and not revised:
        output = _assignment_contract_envelope(run, contract)
    validate_contract_output(contract, run.final_output if output is None else output, output_schema=schema)


def _assignment_contract_envelope(run: Any, contract: dict[str, Any]) -> Any:
    """Validate the declared business envelope, not duplicated host audit copies.

    The original tool receipt and accepted verification stay intact in SQL and
    the scoped manifest. The existing readback checks those independently. The
    frozen contract's JSON bound applies to its business node output, not three
    repeat copies of that output in the host's final diagnostic envelope.
    """
    final = run.final_output
    if (
        run.status != "completed" or len(run.steps) != 1
        or contract.get("delivery_kind") != "envelope" or contract.get("delivery_schema")
    ):
        return final
    step = run.steps[0]
    payload = step.params.get("input")
    if (step.tool_id, step.action) != ("employee", "execute") or not (
        isinstance(payload, dict) and isinstance(payload.get("assignments"), list)
    ):
        return final
    if contract.get("output_schema") != _actions_and_output(run)[1]:
        return final
    from app.application.agent_orchestrator.result_verification import latest_step_call

    call = latest_step_call(run, step)
    nodes = final.get("node_outputs")
    node = nodes.get(step.node_id) if isinstance(nodes, dict) else None
    if (
        call is None or not isinstance(node, dict) or set(nodes) != {step.node_id}
        or step.status != "completed" or call.status != "completed"
        or node.get("execution_receipt") != call.output
        or node.get("verification") != call.metadata.get("verification")
    ):
        return final
    # Only the two exact host copies are omitted; every actual business field
    # stays in the same bounded schema, and the ledger is never rewritten.
    return {"node_outputs": {step.node_id: {
        key: value for key, value in node.items() if key not in {"verification", "execution_receipt"}
    }}}


def _bind_first_child_goal_scope(run: Any, context: dict[str, Any]) -> None:
    """Complete host-derived identities before the initial SQL child admission."""
    goal = run.metadata.get("runtime_goal_contract")
    if goal is None:
        return
    original = run.metadata.get("runtime_context") or {}
    missing = {
        key: context[key] for key in ("parent_task_id", "root_run_id") if original.get(key) is None
    }
    if not missing:
        return
    digest = goals.validate_runtime_goal(run)
    if run.metadata.get("runtime_goal_digest") != digest:
        raise SubtaskContractError("subtask_goal_scope_changed", "原目标合同摘要不一致")
    calls = (run.tool_calls, run.llm_calls, run.retrieval_calls)
    if (
        run.events or any(calls) or run.artifacts or run.final_output
        or run.metadata.get("xiaox_runtime") or "obligations" in goal
    ):
        raise SubtaskContractError(
            "subtask_goal_scope_changed", "已有原目标证据，不能补写子任务身份"
        )
    updated = {key: copy.deepcopy(value) for key, value in goal.items() if key != "digest"}
    updated["scope"].update(missing)
    # The new scope may contain only the missing host identities.
    admitted = copy.copy(run)
    admitted.metadata = {**run.metadata, "runtime_context": context}
    if updated["scope"] != goals.goal_scope(admitted):
        raise SubtaskContractError("subtask_goal_scope_changed", "子任务原有授权范围不能改变")
    digest = goals.canonical_digest(updated)
    run.metadata.update(
        runtime_goal_contract={**updated, "digest": digest}, runtime_goal_digest=digest
    )


def _assignment(parent, context):
    plan = (parent.metadata.get("plan") or {}).get("metadata") or {}
    return (plan.get("assignment_contracts") or {}).get(str(context.get("node_id") or "")) or {}


def _delivery_kind(run, schema):
    if not schema:
        return "envelope"
    return "json_text" if run.metadata.get("runtime_type") == "xiaox" else "node_outputs"


def _next_attempt(task, prior, parent, current):
    return task["attempt"] == prior["attempt"] + 1 and (
        not current or parent.status in {"completed", "failed", "blocked"}
    )


def prepare_subtask_contract(
    run: Any, read_run: Callable[[str], Any], *, initial_admission: bool = False
) -> dict[str, Any] | None:
    """Pure preparation; no parent mutation, budget debit, worker or file creation."""
    context = run.metadata.get("runtime_context") or {}
    if not context.get("parent_run_id"):
        if run.metadata.get(CONTRACT_KEY):
            raise SubtaskContractError("subtask_parent_missing", "合同必须绑定原父任务")
        return None
    parent = _parent(run, read_run)
    if run.metadata.get(CONTRACT_KEY):
        validate_subtask_binding(run, parent)
        return cast("dict[str, Any]", run.metadata[CONTRACT_KEY])
    parent_task = task_context.task_context_of(parent)
    parent_id = parent_task["task_id"]
    if (declared := context.get("parent_task_id")) and str(declared) != parent_id:
        raise SubtaskContractError("subtask_parent_changed", "子任务声明的父任务身份不一致")
    root = str(parent_task.get("root_run_id") or parent.run_id)
    if context.get("root_run_id") and str(context["root_run_id"]) != root:
        raise SubtaskContractError("subtask_root_changed", "子任务根身份与原父任务不一致")
    plan_meta = (run.metadata.get("plan") or {}).get("metadata") or {}
    handoff = bool(plan_meta.get("handoff_request")) and run.plan_id == f"handoff-{parent_id}"
    task = task_context.task_context_of(run)
    task_id = str(context.get("task_id") or task.get("task_id") or run.run_id)
    assignment = _assignment(parent, context)
    relation = "handoff" if handoff else "subtask"
    if assignment:
        identity = assignment.get("employee_id"), assignment.get("objective")
        if identity != (context.get("employee_id"), run.message):
            raise SubtaskContractError("subtask_assignment_changed", "员工执行与冻结派工提案不一致")
        task_id = assignment["task_id"]
    if not handoff and task_id == parent_id:
        if not assignment and task["attempt"] > parent_task["attempt"]:
            relation = "continuation"
            if not _next_attempt(task, parent_task, parent, True):
                raise SubtaskContractError(
                    "subtask_continuation_invalid", "续办必须接续原任务已停止的准确下一次尝试"
                )
        else:
            task_id = "task_" + goals.canonical_digest([parent.run_id, run.run_id])[:40]
    context = copy.deepcopy(context)
    context.update(task_id=task_id, parent_task_id=parent_id, root_run_id=root)
    if initial_admission:
        _bind_first_child_goal_scope(run, context)
    run.metadata["runtime_context"] = context
    task_context.apply_task_context(run, context)
    from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2

    granted, output_schema = _actions_and_output(run)
    if assignment and run.metadata.get("runtime_type") == "xiaox" and (
        not isinstance(granted, list) or run.metadata.get("runtime_employee_catalogue_bound") is False
    ):
        raise SubtaskContractError(
            "subtask_capabilities_unbound", "派工必须具有所选员工当前已核定的工具范围"
        )
    required = assignment.get("required_capabilities") or []
    scope = None
    if isinstance(required, list) and all(isinstance(item, str) for item in required):
        scope = xcagi_core.subtask_actions(
            [f"{tool}.{action}" for tool, action in build_tool_specs_v2()],
            required,
            [] if assignment else list(_delegated_recovery_reads(parent, run, task_id)),
            None if granted is None else list(granted),
        )
    if scope is None:
        raise SubtaskContractError(
            "subtask_capability_missing", "所选员工当前工具范围不满足任务所需能力"
        )
    actions, required, forbidden = scope
    payload = _plan_input(run)
    budget = costs.extract_ai_cost_budget_units(run.metadata, context)
    parent_budget = costs.extract_ai_cost_budget_units(
        parent.metadata, parent.metadata.get("runtime_context")
    )
    if parent_budget is not None:
        def allocated() -> int | None:
            if reservation_aliases(parent, task_id):
                return None
            return allocated_child_budget(parent, lambda: read_run)

        budget = xcagi_core.subtask_limit(parent_budget, allocated, budget)
        if budget is None:
            raise SubtaskContractError("subtask_budget_exceeded", "子任务预算不能超过父任务")
        costs.apply_ai_budget_metadata(run, {"ai_cost_budget_units": budget})
        context["ai_cost_budget_units"] = budget
    goal_digest = parent_goal_digest(parent)
    frozen = freeze_contract(
        {
            "relation": relation,
            "task_id": task_id,
            "run_id": run.run_id,
            "parent_task_id": parent_id,
            "parent_run_id": parent.run_id,
            "root_run_id": root,
            "owner_id": run.user_id,
            "tenant_id": task_models.tenant_id_of_run(run),
            "mod_id": task_models.mod_id_of_run(run),
            "employee_id": str(context.get("employee_id") or ""),
            "objective": run.message,
            "parent_goal_digest": goal_digest,
            "acceptance_conditions": assignment.get("acceptance_conditions")
            or ["输出符合冻结 Schema", "原始业务或模型回执通过现有独立核验"],
            "in_scope": assignment.get("in_scope")
            or ["在原父目标及当前身份、工作区与冻结工具授权范围内完成本任务"],
            "out_of_scope": assignment.get("out_of_scope")
            or ["父任务未授权的目标、账号、租户、Mod、工具及工作区"],
            "input_data": payload,
            "input_schema": {"type": "object"},
            "input_sources": [
                {"kind": "parent_goal", "ref": parent.run_id, "digest": goal_digest},
                {"kind": "host_context", "ref": run.run_id, "digest": goals.canonical_digest(payload)},
            ],
            "output_schema": output_schema,
            "delivery_schema": copy.deepcopy(assignment.get("output_schema") or {}),
            "delivery_kind": _delivery_kind(run, assignment.get("output_schema")),
            "dependency_task_ids": assignment.get("dependency_task_ids") or [],
            "required_capabilities": required,
            "allowed_actions": actions,
            "forbidden_actions": forbidden,
            "workspace": _workspace(run),
            "budget": {"cost_units": budget},
            "deadline": _parent_deadline(parent),
        }
    )
    run.metadata[CONTRACT_KEY] = frozen
    run.add_event(
        "task.contract_frozen",
        "子任务执行合同已校验并冻结",
        {
            "task_id": task_id,
            "parent_run_id": parent.run_id,
            "contract_digest": frozen["digest"],
            "revision": frozen["revision"],
        },
    )
    return frozen


def validate_subtask_binding(
    run: Any, parent: Any, *, current_goal: bool = True
) -> SubtaskContract:
    contract = validate_contract(run.metadata.get(CONTRACT_KEY))
    context = run.metadata.get("runtime_context") or {}
    task, parent_task = map(task_context.task_context_of, (run, parent))
    scope = _scope(run)
    if (
        (contract.run_id, contract.task_id, contract.parent_run_id, contract.parent_task_id)
        != (run.run_id, task["task_id"], parent.run_id, parent_task["task_id"])
        or (contract.owner_id, contract.tenant_id, contract.mod_id) != scope
        or scope != _scope(parent)
        or contract.root_run_id != str(parent_task.get("root_run_id") or parent.run_id)
        or context.get("parent_run_id") != parent.run_id
        or context.get("parent_task_id") != contract.parent_task_id
        or context.get("task_id") != contract.task_id
        or context.get("root_run_id") != contract.root_run_id
        or task.get("root_run_id") != contract.root_run_id
        or str(context.get("employee_id") or "") != contract.employee_id
        or contract.workspace.model_dump() != _workspace(run)
        or (current_goal and contract.parent_goal_digest != parent_goal_digest(parent))
    ):
        raise SubtaskContractError(
            "subtask_binding_changed", "子任务合同的身份、执行者或父目标已改变"
        )
    if not _input_matches(run, contract) or contract.objective != run.message:
        raise SubtaskContractError("subtask_input_changed", "子任务冻结目标或输入已改变")
    if contract.relation == "continuation" and not _next_attempt(
        task, parent_task, parent, current_goal
    ):
        raise SubtaskContractError(
            "subtask_continuation_invalid", "原任务续办身份或前次执行状态已变化"
        )
    assignment = _assignment(parent, context)
    delivery_schema = assignment.get("output_schema") or {}
    delivery_kind = _delivery_kind(run, delivery_schema)
    if contract.delivery_schema != delivery_schema or contract.delivery_kind != delivery_kind:
        raise SubtaskContractError("subtask_delivery_changed", "子任务交付协议与原父派工不一致")
    required = assignment.get("required_capabilities")
    assigned = ("task_id", "employee_id", "objective")
    if contract.dependency_task_ids != (assignment.get("dependency_task_ids") or []) or (
        assignment and (
            any(assignment.get(key) != getattr(contract, key) for key in assigned)
            or (required and sorted(set(required)) != contract.required_capabilities)
        )
    ):
        raise SubtaskContractError(
            "subtask_assignment_changed", "子任务与原父派工的身份或依赖不一致"
        )
    validate_contract_input(contract)
    if contract.cancel_policy != "propagate":
        raise SubtaskContractError("subtask_detach_unsupported", "子任务必须服从原父任务控制")
    return contract


def check_subtask_execution(
    run: Any,
    read_run: Callable[[str], Any],
    *,
    action: str = "",
    read_control: Callable[[str], Any] | None = None,
    admitting: bool = False,
    check_uncontracted_control: bool = False,
) -> None:
    """Fresh pre-effect check. Old receipts remain readable.

    Contracted children must satisfy every frozen ancestor boundary. A business
    transaction also checks the durable control of its original run even when
    there is no child contract (a root or legacy execution).
    """
    context = run.metadata.get("runtime_context") or {}
    contracted = bool(context.get("parent_run_id") and CONTRACT_KEY in (run.metadata or {}))
    if not contracted and not check_uncontracted_control:
        return
    if read_control is None:
        read_control = getattr(getattr(read_run, "__self__", None), "latest_task_control", None)
    current = run
    visited: set[str] = set()
    for _ in range(64):
        if current.run_id in visited:
            raise SubtaskContractError("subtask_parent_cycle", "子任务祖先关系存在循环")
        visited.add(current.run_id)
        control = current.metadata.get("control") or {}
        command = read_control(current.run_id) if read_control is not None else None
        if xcagi_core.subtask_stopped(
            current.status, admitting and current is run, control.get("state")
        ) or task_models.control_stops_execution(command):
            raise SubtaskContractError("subtask_parent_stopped", "原任务或父任务已停止或暂停")
        if not contracted:
            return  # Only the original run is authoritative for an uncontracted write.
        ancestor = (current.metadata.get("runtime_context") or {}).get("parent_run_id")
        if not ancestor:
            break
        parent = _parent(current, read_run)
        contract = validate_subtask_binding(current, parent)
        if (
            current.run_id == run.run_id
            and action
            and (action not in contract.allowed_actions or action in contract.forbidden_actions)
        ):
            raise SubtaskContractError("subtask_action_denied", "动作不在冻结子任务合同范围内")
        if contract.deadline and datetime.now(UTC) >= datetime.fromisoformat(contract.deadline):
            raise SubtaskContractError(
                "subtask_deadline_exceeded", "原任务截止时间已到，未开始新操作"
            )
        current_budget = costs.extract_ai_cost_budget_units(
            current.metadata, current.metadata.get("runtime_context")
        )
        if contract.budget.cost_units is not None and (
            current_budget is None or current_budget > contract.budget.cost_units
        ):
            raise SubtaskContractError("subtask_budget_changed", "子任务预算不得在恢复时扩张")
        current = parent
    else:
        raise SubtaskContractError("subtask_ancestry_limit", "子任务祖先深度超限")


def native_child_result_verified(child: Any, read_run: Callable[[str], Any]) -> bool:
    """Re-read native child evidence through the original receipt and goal verifier."""
    from types import SimpleNamespace

    from app.application.agent_runtime.goal_verification_task import verify_artifact_bytes
    from app.domain.task_lifecycle import agent_runtime_results as results
    from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingStore
    from app.infrastructure.xiaox.receipts import read_call_receipt

    goals.validate_runtime_goal(child)
    binding = XiaoxBinding(child)
    if results.model_unsettled(binding.metadata):
        return False
    reader = SimpleNamespace(
        repository=SimpleNamespace(get=read_run), _validate_goal=XiaoxBindingStore._validate_goal
    )
    rows = []
    for call_id, call in (binding.metadata.get("calls") or {}).items():
        if read_run(str(call.get("child_run_id") or "")) is None:
            return False
        receipt = read_call_receipt(cast("XiaoxBindingStore", reader), binding, call)
        row = copy.deepcopy(call)
        row.update(call_id=call_id, receipt=receipt, state=receipt.get("status"))
        rows.append(row)
    result = child.final_output.get("xiaox_result") or {}
    output = str(result.get("goal_response", result.get("output")) or "")
    goal = child.metadata["runtime_goal_contract"]
    answers = goals.goal_answers(child)
    snapshot = goals.goal_evidence_snapshot(goal, rows, output, answers)
    report = child.metadata.get("runtime_goal_verification") or {}
    verify_artifact_bytes(rows)
    return (
        not snapshot["conflicts"]
        and results.hierarchy_report_verified(child.metadata, rows, report)
        and goals.goal_report_coverage(goal, rows, output, answers, report).get("completed") is True
    )


def saved_employee_call(parent, step_id):
    from app.application.agent_orchestrator.result_verification import latest_step_call

    step = next((item for item in parent.steps if item.step_id == step_id), None)
    return step, latest_step_call(parent, step) if step is not None else None


def verify_native_employee_completion(
    run: Any, step: Any, call: Any, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any] | None:
    """Read a delegated native employee from the host's original SQL step binding."""
    import json

    from app.application.agent_orchestrator.run_audit_scope import project_child_results
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.verification_readback import _report, _scope_matches
    from app.application.agent_runtime.gateway import public_runtime_result
    from app.domain.task_lifecycle import results

    if (step.tool_id, step.action) != ("employee", "execute"):
        return None
    source = "native_employee_run"
    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return _report("inconclusive", "employee_original_run_unavailable", source)
    parent = repository.get(run.run_id)
    if parent is None or not _scope_matches(parent, step, call, context):
        return _report("failed", "employee_native_scope_changed", source)
    original, saved_call = saved_employee_call(parent, step.step_id)
    if saved_call is None or not xcagi_core.employee_call_matches(
        original, saved_call, step, call, output, goals.canonical_digest
    ):
        return _report("failed", "employee_native_call_changed", source)
    employee = str(step.params.get("employee_id") or step.params.get("pack_id") or "")
    children = (repository.get(key) for key in parent.metadata.get("child_results") or {})
    binding, error = xcagi_core.native_employee_child(
        children, parent, step, context, employee, validate_subtask_binding
    )
    if binding is None:
        return _report("failed", error, source) if error else None
    child, contract = binding
    originals = project_child_results(parent, repository.get, require_verified_completion=True)
    proof = originals.get(child.run_id)
    if proof is None:
        return _report("inconclusive", "employee_native_unverified", source)
    rows = [
        row
        for row in results.execution_result_envelopes(output)
        if row.get("runtime") == "xiaox" and row.get("handler") == "agent"
    ]
    expected = public_runtime_result(child.final_output.get("xiaox_result") or {})
    if len(rows) != 1 or rows[0].get("run_id") != child.run_id or not expected:
        return _report("failed", "employee_native_receipt_changed", source)
    actual = {key: value for key, value in rows[0].items() if key != "deduplicated"}
    events = actual.get("run_events")
    if events != expected.get("run_events"):
        original_events = public_runtime_result(
            [event.to_dict() for event in child.events if event.event_type.startswith("runtime.")]
        )
        # The host adds this display projection after persisting the business
        # result. Later lease-release events may extend the original SQL prefix.
        if not isinstance(events, list) or events != original_events[: len(events)]:
            return _report("failed", "employee_native_receipt_changed", source)
        actual["run_events"] = expected.get("run_events")
    retained_admission = (
        rows[0].get("business_completed") is False
        and results.execution_result_pending_state(rows[0]) in _NATIVE_PENDING
    )
    if actual != expected and not retained_admission:
        return _report("failed", "employee_native_receipt_changed", source)
    completed = proof.get("success") is True and child.status == "completed"
    state = proof.get("status")
    if not completed and state not in _NATIVE_PENDING:
        return _report("inconclusive", "employee_native_unverified", source)
    delivery = {
        "employee_id": employee,
        "agent_run_id": child.run_id,
        "task_id": contract.task_id,
        "business_success": completed,
        "status": state,
        "output": expected.get("output", "") if completed else "",
    }
    if completed and contract.delivery_kind == "json_text":
        delivery["delivery"] = json.loads(expected["output"])
    return _report(
        "verified",
        "result_verified",
        source,
        scope="business_effect" if completed else "task_admission",
        admission_verified=True,
        business_effect_verified=completed,
        task_id=child.run_id,
        assignment_task_id=step.node_id,
        contract_digest=contract.digest,
        current_child_status=state,
        **({"verified_delivery": delivery} if completed else {}),
    )
