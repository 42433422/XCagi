"""MCP schemas and safe validation feedback from the existing tool catalog."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from xcagi_core import EXCEL_EXPORT_HINT as EXCEL_EXPORT_HINT
from xcagi_core import WORD_DRAFT_HINT as WORD_DRAFT_HINT
from xcagi_core import (
    XIAOX_INLINE_LIMIT,
    XIAOX_TOOL_NAMES,
    clone_contract,
    inline_schema,
    mcp_schemas,
    task_projection,
)
from xcagi_core import host_read_eligible as host_read_eligible

from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.domain.office_draft import OFFICE_ACTION

if TYPE_CHECKING:
    from jsonschema import ValidationError
    from mcp.types import Tool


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


def inline_contract_supported(spec: ToolActionSpecV2) -> bool:
    """Bound first-layer prompt size; complex refs remain available through search."""
    return inline_schema(json.dumps(spec.input_schema, ensure_ascii=False))


def read_batches(spec, batches):
    pages = (batches or {}).get(spec.tool_id)
    if pages and spec.action == "query":
        field = spec.input_schema.get("properties", {}).get(next(iter(pages[0])), {})
        if field.get("x-exact-array") is True and field.get("maxItems") == 100:
            return pages
    return []


def project_task_tool_definitions(
    definitions: Iterable[Tool], specs: Iterable[ToolActionSpecV2], *, batches=None, publish=None,
) -> list[Tool]:
    """Render and publish the same bounded, authorized snapshot."""
    offers, contracts = [], []
    for spec in specs:
        encoded = json.dumps(spec.input_schema, ensure_ascii=False)
        if not inline_schema(encoded):
            continue
        digest = spec.schema_digest
        read = host_read_eligible(spec)
        pages = len(read_batches(spec, batches)) if read else 0
        offers.append((spec.tool_id, spec.action, spec.description, digest, encoded, read, pages))
        contracts.append((spec, digest))
        if len(offers) == XIAOX_INLINE_LIMIT:
            break

    actions, hint, reads, label = json.loads(task_projection(offers, OFFICE_ACTION))
    projected = []
    for source in definitions:
        if source.name == "execute_read" and not reads:
            continue
        if source.model_fields_set <= {"name", "description", "input_schema"}:
            tool = source.model_copy(update={"input_schema": clone_contract(source.input_schema)})
        else:
            tool = source.model_copy(deep=True)
        if tool.name in {"execute_action", "capability_describe"}:
            properties = tool.input_schema["properties"]
            for field in ("tool_id", "action"):
                properties[field] = {"type": "string"}
            tool.input_schema.pop("allOf", None)
            if tool.name == "execute_action" and actions:
                tool.input_schema["allOf"] = actions
                tool.description += hint
        if tool.name == "execute_read":
            tool.input_schema["oneOf"] = reads
            tool.description += label
        projected.append(tool)
    if publish is not None:
        publish(contracts)
    return sorted(projected, key=lambda tool: tool.name != "execute_read")
