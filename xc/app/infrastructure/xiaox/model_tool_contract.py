"""Validate the controlled Responses tool catalog, output items and streamed arguments."""

from __future__ import annotations

from typing import Any, NoReturn, get_args

from fastapi import HTTPException
from xcagi_core import ModelToolContract, delta_channel

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.infrastructure.llm.response_completion import strict_json_loads
from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

_TOOLS = ModelToolContract(XIAOX_TOOL_NAMES)


class ModelGatewayContractError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ModelOutputItemError(ValueError):
    def __init__(self, reason: str, **fields: str | None) -> None:
        super().__init__("Model output item did not match the controlled response contract")
        self.diagnostic = {"reason": reason, **fields}


def _controlled_tools(tools: Any) -> list[dict[str, Any]]:
    return _TOOLS.select(tools, HTTPException)


def _item_error(reason, kind=None, namespace=None, name=None):
    if reason == "item_type_not_allowed":
        from openai.types.responses import ResponseOutputItem

        # Report only the SDK's public discriminator values, never arbitrary provider text.
        item_models = get_args(get_args(ResponseOutputItem)[0])
        known_type = any(
            kind in get_args(model.model_fields["type"].annotation) for model in item_models
        )
        return _ModelOutputItemError(reason, item_type=kind if known_type else "unrecognized")
    if kind is not None:
        return _ModelOutputItemError(reason, item_type=kind, namespace=namespace, name=name)
    return _ModelOutputItemError(reason)


def _validate_output_item(item: Any) -> None:
    _TOOLS.validate_item(item, _item_error)


def _validate_model_output(response: Any) -> None:
    _TOOLS.validate_response(response, _item_error, _function_arguments, ModelGatewayContractError)


def _function_arguments(raw: Any) -> str:
    """Validate the encoded argument object before the SDK can execute it."""
    try:
        parsed = strict_json_loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        parsed = None
    if not isinstance(parsed, dict):
        raise ModelGatewayContractError("model_tool_arguments_invalid", "Expected a JSON object")
    return canonical_digest(parsed)


def _validated_tool_frames(frames: list[bytes], response: dict[str, Any]) -> list[bytes]:
    """Only release original SDK frames whose tool facts match the final snapshot."""
    output = response["output"]
    final_arguments = {
        index: _function_arguments(item.get("arguments"))
        for index, item in enumerate(output)
        if item.get("type") == "function_call"
    }
    tool_ids = {output[i].get("id") for i in final_arguments} - {None}
    retained: list[bytes] = []
    seen: dict[tuple[str, int], str] = {}
    fragments: dict[int, list[str]] = {}
    arguments_done: set[int] = set()

    def conflict() -> NoReturn:
        raise ModelGatewayContractError(
            "model_tool_stream_conflict", "Streamed tool facts conflict with the final response"
        )

    for frame in frames:
        event = strict_json_loads(frame.removeprefix(b"data: ").strip())
        kind, item = event.get("type"), event.get("item")
        item_event = (
            kind in {"response.output_item.added", "response.output_item.done"}
            and isinstance(item, dict)
            and item.get("type") == "function_call"
        )
        argument_event = kind in {
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        }
        index, item_id = event.get("output_index"), event.get("item_id")
        if not (item_event or argument_event):
            if delta_channel(str(kind)) and (
                index is not None and (type(index) is not int or index in final_arguments)
                or item_id is not None and (not isinstance(item_id, str) or item_id in tool_ids)
            ):
                conflict()
            retained.append(frame)
            continue
        if type(index) is not int or not 0 <= index < len(output):
            conflict()
        final = output[index]
        if final.get("type") != "function_call":
            conflict()
        expected_arguments = final_arguments[index]
        if item_event:
            if any(
                (item.get(key) or "") != (final.get(key) or "")
                for key in ("id", "call_id", "name", "namespace")
            ):
                conflict()
            raw = item.get("arguments")
        else:
            if (
                not final.get("id")
                or item_id != final["id"]
                or ("name" in event and event["name"] != final["name"])
            ):
                conflict()
            raw = event.get("delta" if kind.endswith(".delta") else "arguments")
        if not isinstance(raw, str):
            conflict()
        if kind == "response.function_call_arguments.delta":
            if index in arguments_done:
                conflict()
            fragments.setdefault(index, []).append(raw)
        else:
            digest = raw if kind.endswith(".added") else _function_arguments(raw)
            key = (kind, index)
            if key in seen:
                if seen[key] != digest:
                    conflict()
                continue  # Repeated item/done observations cannot dispatch another action.
            seen[key] = digest
            if kind.endswith(".added"):
                if index in fragments:
                    conflict()
                fragments[index] = [raw]
            else:
                if digest != expected_arguments or (
                    index in fragments
                    and _function_arguments("".join(fragments[index])) != expected_arguments
                ):
                    conflict()
                arguments_done.add(index)
        retained.append(frame)
    for index, chunks in fragments.items():
        if _function_arguments("".join(chunks)) != final_arguments[index]:
            conflict()
    return retained
