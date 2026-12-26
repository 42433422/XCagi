"""MCP schemas and safe validation feedback from the existing tool catalog."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from xcagi_core import mcp_schemas

from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.domain.office_draft import OFFICE_ACTION
from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

if TYPE_CHECKING:
    from jsonschema import ValidationError
    from mcp.types import Tool


EXCEL_EXPORT_HINT = (
    '用 execute_action 提交 {"tool_id":"excel_analysis","action":"export",'
    '"params":{"file_path":"示例.xlsx","rows":[{"品名":"示例","数量":1}]}}。'
    '按原请求填写文件名和数据。单次直接导出无需 assess_task，等真实回执，禁止编造下载链接或审批。'
)
WORD_DRAFT_HINT = (
    '生成 Word 报告用 generate_office_document.execute。经营分析先用 execute_read 查授权的市场和交付总览，区分快照与当日增量。'
    '直接把写好的正文按此结构传入 params，首次用 {"output_format":"docx","draft_publication":'
    '{"title":"报告标题","paragraphs":["完整正文第一段","第二段"],"previous_version":null}}。'
    '不传 prompt、request、文件名或路径，不另调 assess_task。等待原审批及制品回执。'
)


def schema_violation(error: ValidationError) -> dict[str, str | int | float | list[str]]:
    """Show the matching variant's bad field without exposing its instance or message."""
    while error.validator == "oneOf" and error.context and isinstance(error.instance, dict):
        matching = []
        for index, branch in enumerate(error.validator_value):
            if not isinstance(branch, dict):
                continue
            checks = {
                name: field["const"]
                for name, field in (branch.get("properties") or {}).items()
                if isinstance(field, dict) and "const" in field
            }
            if checks and all(
                name in error.instance and error.instance[name] == value
                for name, value in checks.items()
            ):
                matching.append(index)
        if len(matching) != 1:
            break
        child = next(
            (
                item
                for item in error.context
                if item.schema_path and item.schema_path[0] == matching[0]
            ),
            None,
        )
        if child is None:
            break
        error = child
    schema_path = list(error.absolute_schema_path)
    fields = {
        name
        for keyword, name in zip(schema_path, schema_path[1:], strict=False)
        if keyword == "properties"
    }
    path = "$" + "".join(
        f"[{part}]"
        if isinstance(part, int)
        else f".{part}"
        if part in fields and part.isidentifier()
        else ".*"
        for part in list(error.absolute_path)[:12]
    )
    violation: dict[str, str | int | float | list[str]] = {
        "path": path[:180],
        "validator": str(error.validator or "schema")[:32],
    }
    if error.validator == "type":
        from jsonschema import Draft202012Validator

        expected = error.validator_value
        violation["expected"] = expected if isinstance(expected, list) else str(expected)
        violation["received"] = next(
            (
                name
                for name in ("null", "boolean", "string", "array", "object", "integer", "number")
                if Draft202012Validator.TYPE_CHECKER.is_type(error.instance, name)
            ),
            "unknown",
        )
    if (error.validator == "pattern" and len(error.validator_value) <= 256) or error.validator in {
        "maximum",
        "minimum",
        "maxLength",
        "minLength",
        "maxItems",
        "minItems",
    }:
        violation["expected"] = error.validator_value
    if error.validator == "additionalProperties" and not error.schema.get("patternProperties"):
        properties = error.schema.get("properties", {})
        if isinstance(properties, dict) and len(properties) <= 24:
            violation["allowed"] = list(properties)
    if error.validator == "dependentRequired" and isinstance(error.instance, dict):
        violation["missing"] = sorted({
            key for field, keys in error.validator_value.items() if field in error.instance
            for key in keys if key not in error.instance and key.isidentifier()
        })[:4]
    if error.validator == "required" and isinstance(error.instance, dict):
        missing = [
            name
            for name in error.validator_value
            if name not in error.instance and len(name) <= 48 and name.isidentifier()
        ][:4]
        if missing:
            violation["missing"] = missing
    return violation


def action_schema_violation(
    spec: ToolActionSpecV2, params: dict[str, Any]
) -> dict[str, str | int | float | list[str]]:
    from jsonschema import Draft202012Validator, SchemaError
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        validator = Draft202012Validator(spec.input_schema, registry=Registry())
        error = next(validator.iter_errors(params), None)
    except (SchemaError, Unresolvable):
        return {"path": "$", "validator": "schema"}
    return schema_violation(error) if error is not None else {}


def mcp_tool_definitions() -> list[Tool]:
    """Static protocol envelopes only; live business contracts are projected separately."""
    from mcp.types import Tool

    from app.application.agent_runtime.task_complexity import complexity_tool_schema
    from app.domain.task_lifecycle.hierarchy import HierarchyRevision

    definitions = json.loads(mcp_schemas())
    definitions["assess_task"]["inputSchema"] = complexity_tool_schema()
    definitions["task_plan_revise"]["inputSchema"] = HierarchyRevision.model_json_schema()
    plans = ("task_plan_read", "task_plan_revise")
    core = [name for name in XIAOX_TOOL_NAMES if name not in plans]
    return [Tool(name=name, **definitions[name]) for name in (*core, *plans)]


def host_read_eligible(spec: ToolActionSpecV2) -> bool:
    """Only unconditional, idempotent, low-risk reads may omit model control fields."""
    return bool(spec.read_only and spec.idempotent and not spec.approval_required and spec.risk == "low")


def inline_contract_supported(spec: ToolActionSpecV2) -> bool:
    """Bound first-layer prompt size; complex refs remain available through search."""
    encoded = json.dumps(spec.input_schema, ensure_ascii=False)
    # Local references refer to the original schema root, not the MCP envelope.
    return len(encoded.encode("utf-8")) <= 8000 and not any(
        token in encoded for token in ('"$ref"', '"$dynamicRef"', '"$id"', '"$anchor"', '"$dynamicAnchor"')
    )


def read_batches(spec, batches):
    pages = (batches or {}).get(spec.tool_id)
    if pages and spec.action == "query":
        field = spec.input_schema.get("properties", {}).get(next(iter(pages[0])), {})
        if field.get("x-exact-array") is True and field.get("maxItems") == 100:
            return pages
    return []


def project_task_tool_definitions(
    definitions: Iterable[Tool], specs: Iterable[ToolActionSpecV2], *, batches=None,
) -> list[Tool]:
    """Render a small live task projection of the existing authority, never a new catalog."""
    selected = [spec for spec in specs if inline_contract_supported(spec)][:8]
    reads = [spec for spec in selected if host_read_eligible(spec)]

    def pair(spec: ToolActionSpecV2) -> dict[str, Any]:
        return {"tool_id": {"const": spec.tool_id}, "action": {"const": spec.action}}

    def read_params(spec):
        raw = copy.deepcopy(spec.input_schema)
        pages = read_batches(spec, batches)
        if not pages:
            return raw
        return {"oneOf": [
            {"allOf": [raw, {"not": {"required": ["original_batch"]}}]},
            {"type": "object", "required": ["original_batch"], "additionalProperties": False,
             "properties": {"original_batch": {"type": "integer", "minimum": 1, "maximum": len(pages),
                                                "description": "原名单每 100 项一批，按原顺序从 1 开始"}}},
        ]}

    projected = []
    for original in definitions:
        tool = copy.deepcopy(original)
        if tool.name in {"execute_action", "capability_describe"}:
            # Never publish the whole static registry (or the Cartesian product
            # of its tool/action enums). Search remains the full-catalog path.
            for field in ("tool_id", "action"):
                tool.input_schema["properties"][field] = {"type": "string"}
            tool.input_schema.pop("allOf", None)
            if tool.name == "execute_action" and selected:
                if any((spec.tool_id, spec.action) == OFFICE_ACTION for spec in selected):
                    tool.description += " " + WORD_DRAFT_HINT
                if any((spec.tool_id, spec.action) == ("excel_analysis", "export") for spec in selected):
                    tool.description += " " + EXCEL_EXPORT_HINT
                if any((spec.tool_id, spec.action) == ("desktop_automation", "computer_observe") for spec in selected):
                    tool.description += (
                        " 仅当任务确实需要查看桌面应用或网页界面（如当前窗口、界面操作）时才观察界面，"
                        "不要用于文件读写、数据查询、账号密码或系统隐私权限设置；没有对应能力时如实说明。"
                        'tool_id="desktop_automation",action="computer_observe",params={"include_controls":true}。'
                        "操作仅在授权内按当前界面进行，操作后重新观察。"
                    )
                tool.input_schema["allOf"] = [
                    {
                        "if": {"required": ["tool_id", "action"], "properties": pair(spec)},
                        "then": {"properties": {
                            "params": copy.deepcopy(spec.input_schema),
                            "schema_digest": {
                                "type": "string",
                                "description": f"{spec.description[:300]} 当前契约摘要：{spec.schema_digest}",
                            },
                        }},
                    }
                    for spec in selected
                ]
        elif tool.name == "execute_read":
            if not reads:
                continue
            tool.input_schema["oneOf"] = [
                {
                    "description": spec.description[:300],
                    "required": ["tool_id", "action", "params"],
                    "properties": {**pair(spec), "params": read_params(spec)},
                }
                for spec in reads
            ]
            tool.description += " 当前可直接读取：" + "、".join(
                f"tool_id={spec.tool_id}, action={spec.action}（{spec.description[:100]}）" for spec in reads
            )
        projected.append(tool)
    return sorted(projected, key=lambda tool: tool.name != "execute_read")
