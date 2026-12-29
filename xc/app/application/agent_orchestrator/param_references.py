"""Resolve completed direct dependencies before approval, never picking a row by position."""

from __future__ import annotations

import re
import sys
from copy import deepcopy
from typing import Any

from xcagi_core import reference_sites, reference_tokens, reference_value

_FULL = re.compile(r"^\s*\{\{([^{}]+)\}\}\s*$")
_EMBEDDED = re.compile(r"\{\{([^{}]+)\}\}")
_TOKEN = re.compile(r"\[(\d+)\]|\.?([A-Za-z_\u4e00-\u9fff][\w\-\u4e00-\u9fff]*)|([\s\S]+)")
_NO_SELECTION = object()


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
    allowed = {str(item) for item in allowed_sources}
    for location, text in reference_sites(value, False):
        if paths is not None:
            paths.add(location)
        parts = _EMBEDDED.split(text)
        residue = "".join(parts[::2])
        if len(parts) == 1 or "{{" in residue or "}}" in residue:
            return "参数引用格式无效"
        for path in parts[1::2]:
            try:
                tokens = _tokens(path.strip())
            except UnresolvedReference:
                return "参数引用路径无效"
            if len(tokens) < 2 or tokens[0] is None:
                return "参数引用必须包含前序节点和结果字段"
            if tokens[0] not in allowed:
                return f"参数引用的前序节点 {tokens[0]} 未声明为直接依赖"
    return None


def apply_reference_values(payload, replacements):
    """Apply admitted sites to a private copy, including restored employee inputs."""
    for path, value in replacements:
        if not path:
            return value
        target = payload
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return payload


def host_reference_params(
    tool_id: str, action: str, params: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[tuple[Any, ...], dict[str, Any]]]]:
    """Defer only valid employee-local dependencies until each child's own approval gates."""
    if (tool_id, action) != ("employee", "execute"):
        return params, []
    input_params = params.get("input")
    nested = input_params if isinstance(input_params, dict) else {}
    if nested.get("continuity_action", params.get("continuity_action")) != "chain":
        return params, []
    location = ("input", "steps") if "steps" in nested else ("steps",)
    steps = nested.get("steps", params.get("steps"))
    if not isinstance(steps, list) or len(steps) != 4:
        return params, []
    host = deepcopy(params)
    host_steps = host["input"]["steps"] if len(location) == 2 else host["steps"]
    if not isinstance(host_steps, list):
        return params, []
    allowed: set[str] = set()
    deferred = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or not isinstance(step.get("params"), dict):
            return params, []
        identity = str(step.get("step_id") or f"s{index + 1}")
        if identity in allowed or validate_plan_references(step["params"], allowed):
            return params, []
        allowed.add(identity)
        deferred.append(((*location, index, "params"), deepcopy(step["params"])))
        host_steps[index]["params"] = {}
    return host, deferred


def _tokens(path: str) -> list[str | None]:
    # Keep the host's Unicode word and decimal tables, including unsupported characters.
    try:
        return reference_tokens(_TOKEN.findall(path), sys.int_info.str_digits_check_threshold)
    except ValueError as exc:
        raise UnresolvedReference(str(exc) or f"无法识别的引用 {{{{{path}}}}}") from exc


def _lookup(
    outputs: dict[str, Any], path: str, expected_type: str = "", *, selected_row: Any = _NO_SELECTION,
) -> Any:
    value, reason = reference_value(outputs, _tokens(path.strip()), expected_type, selected_row)
    if not reason:
        return deepcopy(value) if isinstance(value, (dict, list)) else value
    message = f"{{{{{path}}}}} {reason}"
    if value is not None:
        raise AmbiguousReference(message, rows=value, path=path)
    raise UnresolvedReference(message)


def substitute_selected_reference(value: str, path: str, selected: Any) -> Any:
    """Replace only the answered reference, preserving other text and placeholders."""
    full = _FULL.match(value)
    if full and full.group(1).strip() == path.strip():
        return deepcopy(selected)
    if not any(match.group(1).strip() == path.strip() for match in _EMBEDDED.finditer(value)):
        raise UnresolvedReference("澄清目标引用已变化，请重新规划任务")
    return _EMBEDDED.sub(
        lambda match: str(selected) if match.group(1).strip() == path.strip() else match.group(0),
        value,
    )


def resolve_references(
    value: Any, outputs: dict[str, Any], problems: list[str], schema: dict[str, Any] | None = None,
    ambiguities: list[AmbiguousReference] | None = None,
) -> Any:
    """Return ``value`` with references substituted; unresolved ones go to ``problems``."""
    schema = schema or {}
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        return {
            k: resolve_references(v, outputs, problems, properties.get(k), ambiguities)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [resolve_references(v, outputs, problems, schema.get("items"), ambiguities) for v in value]
    if not isinstance(value, str) or "{{" not in value:
        return value
    full = _FULL.match(value)
    try:
        if full:
            return _lookup(outputs, full.group(1), str(schema.get("type") or ""))
        return _EMBEDDED.sub(lambda m: str(_lookup(outputs, m.group(1))), value)
    except UnresolvedReference as exc:
        if isinstance(exc, AmbiguousReference) and ambiguities is not None:
            exc.expected_type = str(schema.get("type") or "")
            ambiguities.append(exc)
        problems.append(str(exc))
        return value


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

    spec = tool_spec.build_tool_specs_v2().get((step.tool_id, step.action))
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
        try:
            projections = [
                _lookup(node_outputs, ambiguity.path, ambiguity.expected_type, selected_row=row)
                for row in ambiguity.rows[:20]
            ]
        except UnresolvedReference:
            projections = []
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
