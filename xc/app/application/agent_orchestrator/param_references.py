"""Resolve completed direct dependencies before approval, never picking a row by position."""

from __future__ import annotations

import re
import sys
from typing import Any

from xcagi_core import apply_reference_values as apply_reference_values
from xcagi_core import (
    employee_reference_params,
    plan_reference_error,
    reference_projections,
    reference_sites,
    render_references,
    select_reference,
)

_EMBEDDED = re.compile(r"\{\{([^{}]+)\}\}")
_TOKEN = re.compile(r"\[(\d+)\]|\.?([A-Za-z_\u4e00-\u9fff][\w\-\u4e00-\u9fff]*)|([\s\S]+)")
_SYNTAX = (_EMBEDDED.split, _TOKEN.findall, sys.int_info.str_digits_check_threshold)


class UnresolvedReference(ValueError):
    pass


class AmbiguousReference(UnresolvedReference):
    """前序结果有多条候选；携带候选行，供上层转为澄清而不是直接失败。"""

    def __init__(self, message: str, *, rows: list[Any], path: str) -> None:
        super().__init__(message)
        self.rows = rows
        self.path = path
        self.expected_type = ""


def validate_plan_references(
    value: Any, allowed_sources: set[str] | frozenset[str], *, paths: set[tuple] | None = None
) -> str | None:
    """Reject malformed or undeclared plan references before any tool can run."""
    return plan_reference_error(value, allowed_sources, paths, *_SYNTAX)


def host_reference_params(
    tool_id: str, action: str, params: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[tuple[Any, ...], dict[str, Any]]]]:
    """Defer only valid employee-local dependencies until each child's own approval gates."""
    return employee_reference_params(tool_id, action, params, validate_plan_references)


def substitute_selected_reference(value: str, path: str, selected: Any) -> Any:
    """Replace only the answered reference, preserving other text and placeholders."""
    result, found = select_reference(value, path, selected, _SYNTAX[0])
    if not found:
        raise UnresolvedReference("澄清目标引用已变化，请重新规划任务")
    return result


def resolve_references(
    value: Any, outputs: dict[str, Any], problems: list[str], schema: dict[str, Any] | None = None,
    ambiguities: list[AmbiguousReference] | None = None,
) -> Any:
    """Return ``value`` with references substituted; unresolved ones go to ``problems``."""
    def reject(path, rule, reason, rows, invalid):
        if invalid:
            problems.append(reason or f"无法识别的引用 {{{{{path.strip()}}}}}")
            return
        message = f"{{{{{path}}}}} {reason}"
        if rows is not None and ambiguities is not None:
            exc = AmbiguousReference(message, rows=rows, path=path)
            exc.expected_type = str((rule or {}).get("type") or "")
            ambiguities.append(exc)
        problems.append(message)

    return render_references(value, schema, outputs, _SYNTAX, reject)


def unresolved_placeholders(value: Any) -> list[str]:
    return [text for _, text in reference_sites(value, True)]


def unresolved_message(step_label: str, problems: list[str]) -> str:
    detail = "；".join(dict.fromkeys(problems))[:400]
    return (
        f"步骤「{step_label}」的参数引用了前序结果但无法确定具体值（{detail}），"
        "本步骤未执行；此前已完成的步骤保持不变。请先核对原任务进度，再说明具体的产品、客户或仓库。"
    )


UNRESOLVED_CODE = "unresolved_param_reference"


def refuse_unresolved_step(run: Any, step: Any, node_outputs: dict[str, Any]) -> bool:
    """Freeze concrete values before computing the approval grant or calling a tool."""
    problems: list[str] = []
    from . import tool_spec

    spec = tool_spec.build_tool_specs_v2(tool_id=step.tool_id).get((step.tool_id, step.action))
    ambiguities: list[AmbiguousReference] = []
    host, deferred = host_reference_params(step.tool_id, step.action, dict(step.params or {}))
    schema = spec.input_schema if spec else None
    resolved = resolve_references(host, node_outputs, problems, schema, ambiguities)
    if not problems:
        problems = [f"无法识别的占位符 {p[:80]}" for p in unresolved_placeholders(resolved)]
    if not problems:
        apply_reference_values(resolved, deferred)
        if resolved != step.params:
            step.params = resolved
            run.add_event("step.references_resolved", f"步骤 {step.node_id} 参数引用已解析")
        return False
    mutating = str(getattr(step, "risk", "")) in {"medium", "high"} or any(
        token in str(step.action).lower()
        for token in ("create", "update", "delete", "write", "clear", "correct", "stock_in")
    )
    if ambiguities and mutating:
        from app.application.agent_orchestrator.clarification import pause_for_ambiguous_target

        ambiguity = ambiguities[0]
        sites = reference_sites(step.params, False, "{{" + ambiguity.path + "}}")
        destination = list(sites[0][0]) if sites else []
        projections = reference_projections(
            node_outputs, ambiguity.path, ambiguity.expected_type, ambiguity.rows, _SYNTAX[1], _SYNTAX[2]
        )
        if destination and projections and pause_for_ambiguous_target(
            run, step, ambiguity.rows, field=str(destination[-1]), field_path=destination,
            reference=ambiguity.path, projections=projections,
        ):
            return True

    unsafe = []
    for completed in run.steps:
        if completed.status != "completed":
            continue
        spec = tool_spec.get_tool_action_spec(completed.tool_id, completed.action)
        if not (completed.idempotent and spec and spec.idempotent):
            unsafe.append(completed.step_id)
    if unsafe:
        run.metadata["non_retryable"] = True
        run.metadata["recovery"] = {
            "state": "manual_reconciliation_required", "error_code": UNRESOLVED_CODE, "step_ids": unsafe,
        }
    message = unresolved_message(step.description or step.node_id, problems)
    run.status = step.status = "failed"
    run.error = step.error = message
    step.output = {"success": False, "error_code": UNRESOLVED_CODE, "message": message}
    run.final_output = {
        "node_outputs": dict(node_outputs), "failed_step_id": step.step_id,
        "error": message, "error_code": UNRESOLVED_CODE,
    }
    detail = {"step_id": step.step_id, "node_id": step.node_id, "problems": problems[:5]}
    run.add_event("step.reference_unresolved", message, detail)
    return True
