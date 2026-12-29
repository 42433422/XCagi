"""JSON Schema validation and legacy normalization for existing tool contracts."""

from __future__ import annotations

import json
import re
from functools import cache, lru_cache
from typing import Any

from xcagi_core import allows_empty_value as allows_empty_value
from xcagi_core import plain_contract_json, schema_payload_error
from xcagi_core import type_matches as _type_matches  # noqa: F401 — existing predicate export

from app.application.agent_orchestrator.param_references import validate_plan_references


def _validate_schema_payload(
    schema: dict[str, Any],
    payload: dict[str, Any],
    *,
    subject: str,
    allow_references_from: set[str] | frozenset[str] | None = None,
    allow_missing_fields: set[str] | frozenset[str] | None = None,
    path_prefix: str = "",
) -> tuple[bool, str]:
    error = schema_payload_error(
        schema, payload, subject, path_prefix, validate_plan_references,
        allow_references_from, allow_missing_fields,
    )
    return not error, error


def validate_schema_object(schema: dict[str, Any], payload: dict[str, Any]) -> tuple[bool, str]:
    """Validate the exact execution contract, retaining existing input normalization."""
    return _validate_input_payload(schema or {}, payload)


def _deferred_input_error(error: Any, references: set[tuple], missing: set[str]) -> bool:
    """Filter validator errors, never skip unrelated known fields in a pending plan."""
    if error.validator == "format_unavailable" or not (references or missing):
        return False
    path = tuple(error.absolute_path)

    def allowed_missing(candidate: tuple) -> bool:
        return bool(candidate) and (
            str(candidate[-1]) in missing or ".".join(map(str, candidate)) in missing
        )

    if any(path[: len(reference)] == reference for reference in references):
        return True
    if (error.instance is None or error.instance == "") and allowed_missing(path):
        return True
    if error.validator == "required" and isinstance(error.instance, dict):
        absent = [
            name
            for name in error.validator_value
            if name not in error.instance
            or (isinstance(error.instance[name], str) and not error.instance[name].strip())
        ]
        return bool(absent) and all(allowed_missing((*path, name)) for name in absent)
    if error.context and error.validator in {"anyOf", "oneOf"}:
        branches: dict[Any, list[Any]] = {}
        for child in error.context:
            branches.setdefault(child.schema_path[0], []).append(child)
        # At least one branch must remain possible after only deferred values resolve.
        return any(
            all(_deferred_input_error(child, references, missing) for child in branch)
            for branch in branches.values()
        )
    # A reference somewhere below an object does not make its key presence,
    # a known conditional branch, or an object-level constraint indeterminate.
    return False


def _nonempty_required(validator, required, instance, schema):
    from jsonschema import Draft202012Validator, ValidationError

    yield from Draft202012Validator.VALIDATORS["required"](validator, required, instance, schema)
    if not isinstance(instance, dict):
        return
    properties = schema.get("properties") or {}
    for name in required:
        value = instance.get(name)
        if isinstance(value, str) and not value.strip():
            prop = properties.get(name)
            if isinstance(prop, dict) and (
                prop.get("const") == value or value in prop.get("enum", ()) or prop.get("minLength") == 0
            ):
                continue
            yield ValidationError(f"必填字段 {name} 不能为空")


def _supported_format(validator, declared, instance, schema):
    from jsonschema import Draft202012Validator, ValidationError

    if validator.format_checker is None or declared not in validator.format_checker.checkers:
        yield ValidationError(
            f"工具契约格式 {declared} 的校验器未安装或不受支持",
            validator="format_unavailable",
            validator_value=declared,
        )
    else:
        yield from Draft202012Validator.VALIDATORS["format"](validator, declared, instance, schema)


@cache
def _validator_class():
    from jsonschema import Draft202012Validator, validators

    return validators.extend(
        Draft202012Validator, {"required": _nonempty_required, "format": _supported_format}
    )


@lru_cache(maxsize=256)
def _input_validator(source: str, formats: tuple):
    """Reuse only compiled contracts. Format availability can change at runtime."""
    from jsonschema import Draft202012Validator, FormatChecker
    from referencing import Registry

    schema = json.loads(source)
    Draft202012Validator.check_schema(schema)
    checker = FormatChecker()
    checker.checkers = dict(formats)
    checker.checks("phone")(
        lambda value: not isinstance(value, str) or re.fullmatch(r"1\d{10}", value) is not None
    )
    validator = _validator_class()(schema, registry=Registry(), format_checker=checker)
    return validator, '"array"' in source or '"reference_id"' in source


_encode_schema = json.JSONEncoder(ensure_ascii=False, allow_nan=False).encode


def _validate_input_payload(
    schema: dict[str, Any],
    payload: dict[str, Any],
    *,
    allow_references_from: set[str] | frozenset[str] | None = None,
    allow_missing_fields: set[str] | frozenset[str] | None = None,
) -> tuple[bool, str]:
    from jsonschema import FormatChecker, SchemaError
    from referencing.exceptions import Unresolvable

    if not isinstance(payload, dict):
        return False, "参数必须是 object"
    try:
        if not plain_contract_json(payload):
            json.dumps(payload, allow_nan=False)
        validator, normalize = _input_validator(_encode_schema(schema), tuple(FormatChecker.checkers.items()))
    except (SchemaError, TypeError, ValueError, RecursionError, Unresolvable):
        return False, "工具契约或参数不是有效的 JSON Schema/JSON 对象"
    references: set[tuple] = set()
    if allow_references_from is not None:
        reference_error = validate_plan_references(payload, allow_references_from, paths=references)
        if reference_error:
            return False, reference_error
    # Legacy conversion only. Draft 2020-12 decides acceptance.
    if normalize:
        _validate_schema_payload(
            validator.schema, payload, subject="参数",
            allow_references_from=allow_references_from, allow_missing_fields=allow_missing_fields,
        )
    try:
        missing = {re.sub(r"\[(\d+)\]", r".\1", key) for key in allow_missing_fields or ()}
        for error in validator.iter_errors(payload):
            if not _deferred_input_error(error, references, missing):
                break
        else:
            return True, ""
    except (SchemaError, Unresolvable, RecursionError):
        return False, "工具契约无法解析；外部 Schema 引用不得触发网络请求"
    location = ".".join(str(part) for part in error.absolute_path) or "$"
    if error.validator == "required":
        return False, f"参数 {location} 缺少或为空的必填字段：{', '.join(error.validator_value)}"
    if error.validator == "format_unavailable":
        return False, error.message
    if error.validator == "maxItems":
        return False, f"参数 {location} 数量超限，请按契约拆分批次；原参数未截断"
    return False, f"参数 {location} 不符合工具契约（{error.validator}）"
