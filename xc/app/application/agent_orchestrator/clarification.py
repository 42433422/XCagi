"""Represent unanswered planner clarification as an interaction, never a tool call."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any
from uuid import UUID

from xcagi_core import (
    clarification_candidates,
    clarification_fields,
    clarification_target,
    same_planned_call,
)

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec, validate_tool_call
from app.application.workflow.clarification_inputs import (
    apply_input_fields,
    clarification_field,
    input_field_schema,
    missing_tool_fields,
)
from app.utils.path_io.json_records import canonical_digest


class ClarificationAnswerError(ValueError):
    """The answer does not resolve the currently pending input request."""


def _waiting_question(run: AgentRun, step_id: str) -> AgentStep | None:
    step = next((item for item in run.steps if item.step_id == step_id), None)
    if run.status == "waiting_user" and step and step.status == "waiting_user":
        if (step.tool_id, step.action) == ("clarify", "ask"):
            return step
    return None


def validate_workbook_upload_answer(
    run: AgentRun, *, step_id: str, parameters: dict[str, Any], upload_id: Any
) -> str:
    """Preflight the explicit single-workbook answer without changing the original run."""
    if parameters != {"file_path": upload_id} or run.status != "waiting_user":
        raise ClarificationAnswerError("文件答案必须对应当前待补答步骤")
    step = _waiting_question(run, step_id)
    if step is None:
        raise ClarificationAnswerError("当前没有对应的待回答问题")
    detail = step.params.get("clarification")
    target = next((item for item in run.steps if item.node_id == step.params.get("target_node_id")), None)
    if (
        not isinstance(detail, dict)
        or detail.get("reason") != "missing_required"
        or detail.get("missing_fields") != ["file_path"]
        or target is None
        or (target.tool_id, target.action, target.status) != ("excel_analysis", "structure", "pending")
        or set(missing_tool_fields(target.tool_id, target.action, target.params)) != {"file_path"}
    ):
        raise ClarificationAnswerError("当前问题不是待补充的单工作簿结构分析")
    return _workbook_digests(run, target, parameters, [upload_id])[upload_id]


def _workbook_digests(
    run: AgentRun, target: AgentStep, parameters: dict[str, Any], selected: list[str]
) -> dict[str, str]:
    """Validate the complete selection without replacing existing attachment grants."""
    from app.application.agent_orchestrator.attachment_inputs import (
        AttachmentInputError,
        resolve_attachment_inputs,
    )

    try:
        if any(not isinstance(value, str) or str(UUID(value)) != value for value in selected):
            raise ValueError
    except ValueError as exc:
        raise ClarificationAnswerError("请使用原上传回执 ID") from exc
    if len(set(selected)) != len(selected):
        raise ClarificationAnswerError("请选择两份不同的工作簿")
    context = run.metadata.get("runtime_context")
    if not isinstance(context, dict):
        raise ClarificationAnswerError("原任务附件授权不可核验")
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    if actor_tool_denial(target.tool_id, target.action, context, {**target.params, **parameters}):
        raise ClarificationAnswerError("原任务读取工作簿的授权已失效")
    ids = context.get("attachment_upload_ids")
    if "attachment_upload_ids" in context and (
        not isinstance(ids, list) or any(value not in ids for value in selected)
    ):
        raise ClarificationAnswerError("文件与原任务附件身份冲突")
    # Keep the original attachment set if present; never silently replace it.
    selected_context = {**context, "attachment_upload_ids": ids if ids is not None else selected}
    try:
        artifacts = resolve_attachment_inputs(selected_context)
    except AttachmentInputError as exc:
        raise ClarificationAnswerError("上传文件不可核验，请重新选择") from exc
    confirmed = context.get("_clarification_workbook_digests", {})
    if not isinstance(confirmed, dict):
        raise ClarificationAnswerError("原任务工作簿摘要不可核验")
    digests = {}
    for upload_id in selected:
        matching = [item for item in artifacts if item.get("metadata", {}).get("upload_id") == upload_id]
        if len(matching) != 1 or matching[0]["metadata"].get("suffix") != ".xlsx":
            raise ClarificationAnswerError("请选择有效的 XLSX 工作簿")
        item = matching[0]
        if any(row is not item and row.get("name") == item.get("name") for row in artifacts):
            raise ClarificationAnswerError("同名附件身份不明确，请核对原任务附件")
        digest = item["metadata"].get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ClarificationAnswerError("无法核对原工作簿内容摘要")
        if upload_id in confirmed and confirmed[upload_id] != digest:
            raise ClarificationAnswerError("原任务工作簿内容已变化")
        digests[upload_id] = digest
    return digests


def _workbook_pair_question(target: AgentStep, detail: dict[str, Any]) -> bool:
    keys = target.params.get("join_keys")
    return (
        (target.tool_id, target.action, target.status) == ("excel_join_compare", "join", "pending")
        and detail.get("reason") == "missing_required"
        and detail.get("missing_fields") == ["file_paths"]
        and isinstance(keys, list)
        and bool(keys)
        and all(isinstance(key, str) and key.strip() for key in keys)
        and missing_tool_fields(target.tool_id, target.action, target.params) == ["file_paths"]
    )


def _control_binding(run: AgentRun, step: AgentStep) -> dict[str, Any]:
    from app.application.agent_orchestrator.result_verification import _scope

    return {
        "scope": _scope(run, run.metadata.get("runtime_context") or {}),
        "step_id": step.step_id,
        "node_id": step.node_id,
        "tool_id": step.tool_id,
        "action": step.action,
        "input_sha256": canonical_digest(step.params),
        "output_sha256": canonical_digest(step.output),
    }


def control_verification_report(run: AgentRun, step: AgentStep) -> dict[str, Any] | None:
    """An original host answer is a control decision, never a business receipt."""
    if (
        (step.tool_id, step.action, step.status) != ("clarify", "ask", "completed")
        or step.output.get("answer_confirmed") is not True
        or any(call.step_id == step.step_id for call in run.tool_calls)
    ):
        return None
    from app.application.agent_orchestrator.result_verification import PROTOCOL

    try:
        expected = _control_binding(run, step)
        for event in reversed(run.events):
            if (
                event.run_id == run.run_id
                and event.event_type
                in {"step.plan_confirmation_answered", "step.clarification_answered"}
                and event.data.get("answered_by") == run.user_id
                and expected in (event.data.get("control_receipts") or [])
            ):
                return {
                    "protocol": PROTOCOL,
                    "status": "not_required",
                    "accepted": True,
                    "code": "host_control_answer_confirmed",
                    "checks": [
                        {
                            "check_id": "original_control_answer",
                            "status": "passed",
                            "source": "host_confirmation_event",
                            "evidence": {
                                "event_id": event.event_id,
                                "binding_sha256": canonical_digest(expected),
                                "business_effect_verified": False,
                            },
                        }
                    ],
                }
    except (TypeError, ValueError, OverflowError):
        return None
    return None


def find_waiting_step(run: AgentRun, *, approved_step_id: str = "") -> AgentStep | None:
    """Select the pending interaction, optionally constrained to an approved step."""
    wanted = str(approved_step_id or "").strip()
    return next(
        (
            step
            for step in run.steps
            if step.status == "waiting_user"
            and (not wanted or wanted in {step.step_id, step.node_id})
        ),
        None,
    )


def is_planning_clarification(run: AgentRun, step: AgentStep) -> bool:
    """Only an unanswered, standalone planning question may replace its empty graph."""
    from app.application.workflow.workflow_types import plan_from_dict, validate_plan_graph

    plan = plan_from_dict(run.metadata.get("plan"))
    return bool(
        plan
        and not validate_plan_graph(plan)
        and plan.metadata.get("planning_clarification") is True
        and len(plan.nodes) == len(run.steps) == 1
        and run.steps[0].step_id == step.step_id
        and run.status == step.status == "waiting_user"
        and not run.tool_calls
        and (step.tool_id, step.action) == ("clarify", "ask")
        and step.params.get("clarification") == {"reason": "planning_scope"}
        and not step.params.get("target_node_id")
        and plan.nodes[0].node_id == step.node_id
        and plan.nodes[0].params == step.params
        and not plan.nodes[0].depends_on
        and not plan.nodes[0].branches
        and plan.nodes[0].next is None
    )


def is_plan_confirmation(step: AgentStep) -> bool:
    """计划级确认：澄清不绑定具体节点，只做「继续/取消」闸门。

    ``clarify.ask`` 有两种形态：绑定 ``target_node_id`` 的用于补参数；不绑定的
    只能是计划级确认。后者绝不能走「丢弃旧计划重新规划」的分支——旧计划可能已经
    执行过预览步骤，重规划既不安全也无法让用户继续。
    """
    if (step.tool_id, step.action) != ("clarify", "ask"):
        return False
    if str(step.params.get("target_node_id") or "").strip():
        return False
    detail = step.params.get("clarification")
    return not isinstance(detail, dict) or not detail


def apply_plan_confirmation(run: AgentRun, *, step_id: str, confirmed: bool) -> None:
    """把计划级确认的答复写回同一个持久化计划（不重建计划）。"""
    step = _waiting_question(run, step_id)
    if step is None or not is_plan_confirmation(step):
        raise ClarificationAnswerError("当前没有等待确认的计划")
    step.status = "completed" if confirmed else "failed"
    step.output = {
        **step.output,
        "answer_confirmed": bool(confirmed),
        "requires_confirmation": False,
        "confirmed": bool(confirmed),
    }
    run.status = "queued" if confirmed else "cancelled"
    run.error = "" if confirmed else "用户取消确认"
    if not confirmed:
        step.error = run.error
    run.final_output = {}
    run.add_event(
        "step.plan_confirmation_answered",
        "计划级确认已答复",
        {
            "step_id": step.step_id,
            "confirmed": bool(confirmed),
            "answered_by": run.user_id,
            "control_receipts": [_control_binding(run, step)] if confirmed else [],
        },
    )


def apply_clarification_answer(
    run: AgentRun,
    *,
    step_id: str,
    parameters: dict[str, Any],
    confirmed: bool = False,
    allowed_fields: set[str] | None = None,
    answered_by: str | None = None,
    _prepare_contract_revision: bool = True,
) -> None:
    """Apply a bounded answer to the exact clarification node in the durable plan."""
    previous = deepcopy(run) if run.metadata.get("subtask_contract") else None
    if previous is not None and str(answered_by or "") != run.user_id:
        raise ClarificationAnswerError("子任务合同修订须由原任务所有者答复")
    step = _waiting_question(run, step_id)
    if step is None:
        raise ClarificationAnswerError("当前没有对应的待回答问题")
    target_id = step.params.get("target_node_id")
    target = next((item for item in run.steps if item.node_id == target_id), None)
    if target is None or target.status != "pending":
        raise ClarificationAnswerError("澄清目标已变化，请重新规划任务")
    reference_receipts = run.metadata.get("reference_clarifications", {})
    if not isinstance(reference_receipts, dict):
        raise ClarificationAnswerError("原引用澄清凭据无效")
    reference_receipt = reference_receipts.get(step.step_id)
    if reference_receipt is not None and (
        not isinstance(reference_receipt, dict)
        or reference_receipt.get("target_node_id") != target.node_id
        or reference_receipt.get("target_params") != target.params
        or reference_receipt.get("question_params") != step.params
        or reference_receipt.get("answer") is not None
        or (
            (run.metadata.get("runtime_context") or {}).get("source") == "xiaox_runtime"
            and str(answered_by or "") != run.user_id
        )
    ):
        raise ClarificationAnswerError("原引用澄清凭据或答复身份已变化")
    spec = get_tool_action_spec(target.tool_id, target.action)
    missing = set(missing_tool_fields(target.tool_id, target.action, target.params))
    from app.domain.shipment.shipment_inputs import shipment_call_payload

    shipment = shipment_call_payload(target.tool_id, target.action, target.params)
    detail = step.params.get("clarification")
    detail = detail if isinstance(detail, dict) else {}
    reason = str(detail.get("reason") or "")
    candidate = deepcopy(target.params)
    pending_fields: set[str] = set()
    siblings = []
    for other in run.steps:
        if (
            other.status != "pending"
            or (other.tool_id, other.action) != ("clarify", "ask")
            or other.params.get("target_node_id") != target.node_id
        ):
            continue
        question = other.params.get("clarification")
        if not isinstance(question, dict):
            continue
        if question.get("reason") == "missing_required":
            keys = question.get("missing_fields", [])
            pending_fields.update(map(str, keys))
            siblings.append((other, {str(k) for k in keys if isinstance(k, (str, int))}))
        elif question.get("reason") == "ambiguous_target":
            pending_fields.add(str(question.get("field") or "id"))
    if reason == "missing_required":
        allowed_missing = {str(value) for value in detail.get("missing_fields", [])}
        if not parameters or not set(parameters) <= (missing & allowed_missing):
            raise ClarificationAnswerError("请一次补齐当前问题列出的全部必填参数")
        payload = (
            shipment_call_payload(target.tool_id, target.action, candidate)
            if shipment is not None
            else candidate
        )
        assert payload is not None
        # Shipment aliases share the same question paths as canonical products.
        if (
            shipment is not None
            and "products" not in payload
            and isinstance(payload.get("items"), list)
        ):
            payload["products"] = payload.pop("items")
        try:
            apply_input_fields(payload, deepcopy(parameters))
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ClarificationAnswerError("明细结构已变化，请重新规划任务") from exc
        remaining = set(missing_tool_fields(target.tool_id, target.action, candidate))
        if remaining & allowed_missing or remaining - pending_fields:
            raise ClarificationAnswerError("请一次补齐当前问题列出的有效必填参数")
    elif reason in {"ambiguous_target", "missing_target"}:
        nested = (target.tool_id, target.action) == ("business_db", "write")
        try:
            selected = clarification_target(
                parameters, detail.get("candidates") or [], nested, reason == "ambiguous_target"
            )
        except ValueError as exc:
            raise ClarificationAnswerError(str(exc)) from exc
        candidate_id = selected["id"]
        destination = detail.get("field_path")
        if destination:
            from app.application.agent_orchestrator.param_references import (
                UnresolvedReference,
                substitute_selected_reference,
            )

            try:
                parent: Any = candidate
                for key in destination[:-1]:
                    parent = parent[key]
                original = parent[destination[-1]]
                if not isinstance(original, str):
                    raise UnresolvedReference("澄清目标引用已变化")
                parent[destination[-1]] = substitute_selected_reference(
                    original, detail["reference"], selected["source_value"]
                )
            except (KeyError, IndexError, TypeError, UnresolvedReference) as exc:
                raise ClarificationAnswerError("澄清目标引用已变化，请重新规划任务") from exc
        elif nested:
            candidate["payload"] = {**dict(candidate.get("payload") or {}), "id": candidate_id}
        else:
            candidate[str(detail.get("field") or "id")] = candidate_id
    else:
        fields = step.output.get("fields") if isinstance(step.output, dict) else None
        error = clarification_fields(reason, parameters, fields, set(allowed_fields or ()))
        if error:
            raise ClarificationAnswerError(error)
        if parameters:
            candidate.update(deepcopy(parameters))
        if not confirmed and detail.get("requires_confirmation", True):
            raise ClarificationAnswerError("请明确回答该操作的澄清问题")
    if confirmed and reference_receipt is None and spec is not None:
        if isinstance(spec.input_schema, dict) and "confirmed" in (spec.input_schema.get("properties") or {}):
            candidate["confirmed"] = True
    candidate.pop("candidates", None)
    candidate.pop("_candidates", None)
    candidate_missing = set(missing_tool_fields(target.tool_id, target.action, candidate))
    allowed_missing = pending_fields & candidate_missing
    if spec is not None:
        allowed_missing.update(
            key
            for key in ("user_id", "tenant_id")
            if key in (spec.input_schema.get("required") or []) and candidate.get(key) in (None, "")
        )
    validation = validate_tool_call(
        target.tool_id,
        target.action,
        candidate,
        allow_references_from=set(target.depends_on),
        allow_missing_fields=allowed_missing,
    )
    if not validation.ok:
        raise ClarificationAnswerError(validation.message)
    # Validate and update a candidate full graph before changing live state. The
    # durable plan and its AgentSteps must never diverge across clarification.
    from app.application.workflow.workflow_types import (
        plan_fingerprint,
        plan_from_dict,
        plan_to_dict,
        validate_plan_graph,
    )

    candidate_plan = plan_from_dict(run.metadata.get("plan"))
    if candidate_plan is None:
        raise ClarificationAnswerError("持久化计划缺失，请重新规划后补充信息")
    nodes = candidate_plan.nodes
    plan_target = next((node for node in nodes if node.node_id == target.node_id), None)
    if plan_target is None or not same_planned_call(plan_target, target):
        raise ClarificationAnswerError("澄清目标与持久化计划不一致，请重新规划")
    candidate_clarification = next((node for node in nodes if node.node_id == step.node_id), None)
    if (
        candidate_clarification is None
        or (candidate_clarification.tool_id, candidate_clarification.action) != ("clarify", "ask")
        or candidate_clarification.params != step.params
    ):
        raise ClarificationAnswerError("澄清步骤与持久化计划不一致，请重新规划")
    plan_target.params = candidate
    # Remove the temporary incomplete-input exception before the graph can resume.
    candidate_clarification.params.update(target_node_id="", clarification={})
    from app.application.workflow.planning_graph_policy import validate_required_params
    from app.application.workflow_registry_app import get_workflow_tool_registry

    plan_error = validate_plan_graph(candidate_plan) or validate_required_params(
        candidate_plan, get_workflow_tool_registry()
    )
    if plan_error:
        raise ClarificationAnswerError(f"补充信息后计划校验失败：{plan_error}")
    # Keep the left/right order in the original plan. Freeze both digests only
    # after the complete plan and the entire selection have passed preflight.
    if _workbook_pair_question(target, detail):
        selected = parameters.get("file_paths")
        if (
            str(answered_by or "") != run.user_id
            or set(parameters) != {"file_paths"}
            or not isinstance(selected, list)
            or len(selected) != 2
        ):
            raise ClarificationAnswerError("请由原任务所有者按左右顺序选择两份工作簿")
        digests = _workbook_digests(run, target, parameters, selected)
        context = run.metadata["runtime_context"]
        context.setdefault("attachment_upload_ids", list(selected))
        context.setdefault("_clarification_workbook_digests", {}).update(digests)
    # Invalid answers leave both the pending request and full plan untouched.
    target.params = candidate
    if reference_receipt is not None:
        reference_receipt["answer"] = {
            "answered_by": str(answered_by or ""),
            "parameters": deepcopy(parameters),
            "result_params": deepcopy(candidate),
        }
    step.params = deepcopy(candidate_clarification.params)
    run.metadata["plan"] = plan_to_dict(candidate_plan)
    step.status = "completed"
    step.output = {
        **step.output,
        "answer_confirmed": True,
        "requires_confirmation": False,
        "confirmed": bool(confirmed),
    }
    answered_steps = [step]
    for other, fields in siblings:
        if fields.isdisjoint(candidate_missing):
            other.status = "completed"
            other.output = {"answer_confirmed": True, "resolved_by_step_id": step.step_id}
            answered_steps.append(other)
    run.final_output = {}
    run.error = ""
    run.add_event(
        "step.clarification_answered",
        "执行参数已补齐",
        {
            "step_id": step.step_id,
            "target_node_id": target.node_id,
            "fields": sorted(parameters),
            "plan_sha256": plan_fingerprint(candidate_plan),
            "answered_by": run.user_id,
            "control_receipts": [_control_binding(run, answered) for answered in answered_steps],
            "answer": {
                "parameters": deepcopy(parameters),
                "confirmed": bool(confirmed),
                "allowed_fields": sorted(allowed_fields or ()),
            },
        },
    )
    from app.application.agent_orchestrator.observation_contract import record_user_feedback

    # The answer and revised remaining plan share the caller's existing CAS.
    # This proves what the original user corrected, not a business effect.
    if _prepare_contract_revision:
        # The internal contract replay first restores the original answer's
        # event identity, then invokes this same observation projection.
        record_user_feedback(run, run.events[-1], step=step)
    if previous is not None and _prepare_contract_revision:
        from app.application.agent_orchestrator.subtask_contract_sql import (
            prepare_clarification_revision,
        )

        prepare_clarification_revision(run, previous)


def pause_for_clarification(run: AgentRun, step: AgentStep, outputs: dict | None = None) -> bool:
    from app.domain.shipment.shipment_inputs import (
        missing_shipment_fields,
        resolve_shipment_product_source,
        shipment_call_payload,
    )

    payload = shipment_call_payload(step.tool_id, step.action, step.params)
    if payload is not None and step.tool_id == "business_db":
        if payload.get("product_source_node"):
            payload = step.params["payload"] = resolve_shipment_product_source(
                payload, outputs or {}
            )
        missing = missing_shipment_fields(payload)
        if missing:
            run.status = "blocked"
            step.error = run.error = "请补充有效出货参数：" + "、".join(missing)
            return True
    if (step.tool_id, step.action) != ("clarify", "ask"):
        return False
    step.status = "waiting_user"
    run.status = "waiting_user"
    step.output = {
        "requires_confirmation": True,
        "question": str(step.params.get("question") or "请补充执行所需的信息"),
        "target_node_id": str(step.params.get("target_node_id") or ""),
    }
    target = next(
        (item for item in run.steps if item.node_id == step.params.get("target_node_id")), None
    )
    spec = get_tool_action_spec(target.tool_id, target.action) if target else None
    labels = {
        "unit_name": "客户单位",
        "name_or_model": "产品名称或型号",
        "quantity": "数量",
        "warehouse_id": "仓库编号",
        "product_id": "产品编号",
        "customer_id": "客户编号",
        "amount": "金额",
        "transaction_type": "收支类型",
    }
    required_fields = (
        missing_tool_fields(target.tool_id, target.action, target.params) if target else []
    )
    detail = step.params.get("clarification") or {}
    detail = detail if isinstance(detail, dict) else {}
    if detail.get("reason") == "missing_required":
        required_fields = [
            key for key in required_fields if key in detail.get("missing_fields", [])
        ]
    elif detail.get("reason") == "ambiguous_target":
        required_fields = [
            key for key in required_fields if key == str(detail.get("field") or "id")
        ]
    step.output["fields"] = [
        clarification_field(key, field, labels.get(key, key))
        for key in required_fields
        for field in [input_field_schema(spec.input_schema if spec else {}, key)]
    ]
    single = (
        target and spec and (target.tool_id, target.action) == ("excel_analysis", "structure")
        and detail.get("reason") == "missing_required"
        and detail.get("missing_fields") == required_fields == ["file_path"]
    )
    if single or (target and spec and _workbook_pair_question(target, detail)):
        from app.application.agent_orchestrator.attachment_inputs import MAX_ATTACHMENT_BYTES

        step.output["fields"][0].update(
            label="工作簿" if single else "合并工作簿",
            input_kind="workbook_upload" if single else "workbook_pair",
            accept=".xlsx", max_bytes=MAX_ATTACHMENT_BYTES,
        )
    if target and target.tool_id == "sales" and target.action in {"quote", "create_order"}:
        from app.domain.product.sales_quote_inputs import quote_question_fields

        step.output["fields"] = [
            field
            for field in quote_question_fields(target.params)
            if field["key"] in required_fields
        ]
    run.final_output = {"clarification": {"step_id": step.step_id, **step.output}}
    run.add_event("step.clarification_required", step.output["question"], run.final_output)
    return True


def _candidate_rows(rows: list[Any], projections: list[Any] | None = None) -> list[dict[str, Any]]:
    sources = None if projections is None else [deepcopy(projections[i]) for i in range(min(20, len(rows)))]
    candidates = []
    for index, row in clarification_candidates(rows):
        if sources is not None:
            row["source_value"] = sources[index]
        candidates.append(row)
    return candidates


def _ambiguous_field(params: Any, path: str) -> list[str | int]:
    token = "{{" + path + "}}"

    def walk(value: Any, destination: list[str | int]) -> list[str | int]:
        if isinstance(value, dict):
            children = ((str(k), v) for k, v in value.items())
        elif isinstance(value, (list, tuple)):
            children = enumerate(value)
        else:
            return destination if isinstance(value, str) and token in value else []
        for key, child in children:
            if found := walk(child, [*destination, key]):
                return found
        return []

    return walk(params, [])


def pause_for_ambiguous_target(
    run: AgentRun,
    step: AgentStep,
    rows: list[Any],
    *,
    field: str = "",
    field_path: list[str | int] | None = None,
    reference: str = "",
    projections: list[Any] | None = None,
) -> bool:
    """执行期把「多候选引用」转为澄清：插入 clarify 步骤并等待用户选择。"""
    from app.application.workflow.workflow_types import WorkflowNode, plan_from_dict, plan_to_dict

    candidates = _candidate_rows(rows, projections)
    if not candidates:
        return False
    target_field = str(field or "id")
    labels: list[str] = []
    for index, candidate in enumerate(candidates, start=1):
        name = str(candidate.get("name") or "").strip()
        cid = str(candidate.get("id") or "")
        labels.append(f"{index}. {name}（#{cid}）" if name else f"{index}. #{cid}")
    question = "检测到多个匹配目标，请选择要操作的对象：\n" + "\n".join(labels)
    detail: dict[str, Any] = {
        "reason": "ambiguous_target",
        "node_id": step.node_id,
        "field": target_field,
        "candidates": candidates,
        "question": question,
    }
    if field_path:
        detail.update(field_path=list(field_path), reference=reference)
    plan = plan_from_dict(run.metadata.get("plan")) if run.metadata.get("plan") else None
    used_ids = {item.node_id for item in run.steps}
    if plan is not None:
        used_ids.update(node.node_id for node in plan.nodes)
    base_id = f"{step.node_id}_clarify"
    clarify_node_id = next(
        node_id
        for index in range(len(used_ids) + 1)
        if (node_id := base_id if index == 0 else f"{base_id}_{index}") not in used_ids
    )
    params = {
        "question": question,
        "answer_key": "confirmed",
        "target_node_id": step.node_id,
        "clarification": detail,
    }
    question_node: dict[str, Any] = {
        "node_id": clarify_node_id, "tool_id": "clarify", "action": "ask",
        "risk": "low", "idempotent": True, "description": "多候选目标澄清",
    }
    clarify_node = WorkflowNode(**question_node, params=params)
    clarify_step = AgentStep(
        **question_node,
        params=dict(params),
        status="waiting_user",
        output={
            "requires_confirmation": True,
            "question": question,
            "target_node_id": step.node_id,
            "candidates": candidates,
        },
    )
    if reference and field_path:
        receipts = run.metadata.setdefault("reference_clarifications", {})
        receipts[clarify_step.step_id] = {
            "version": 1,
            "sequence": len(receipts),
            "node_id": clarify_node_id,
            "target_node_id": step.node_id,
            "target_params": deepcopy(step.params),
            "question_params": deepcopy(params),
            "source_outputs": {
                source.node_id: canonical_digest(source.output)
                for source in run.steps
                if source.node_id in step.depends_on and source.status == "completed"
            },
        }
    index = next(
        (position for position, item in enumerate(run.steps) if item.step_id == step.step_id),
        len(run.steps),
    )
    run.steps.insert(index, clarify_step)
    step.status = "pending"
    step.error = ""
    step.output = {}
    if plan is not None:
        node_index = next(
            (position for position, node in enumerate(plan.nodes) if node.node_id == step.node_id),
            len(plan.nodes),
        )
        plan.nodes.insert(node_index, clarify_node)
        run.metadata["plan"] = plan_to_dict(plan)
    run.status = "waiting_user"
    run.error = ""
    run.final_output = {"clarification": {"step_id": clarify_step.step_id, **clarify_step.output}}
    run.add_event(
        "run.ambiguous_target_paused",
        "前序结果存在多个候选，已暂停并请求用户选择",
        {"node_id": step.node_id, "candidates": len(candidates), "field": target_field},
    )
    return True
