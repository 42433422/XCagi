"""Validate the controlled Responses tool catalog, output items and streamed arguments."""

from __future__ import annotations

from typing import Any, get_args

from xcagi_core import ModelToolContract

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.infrastructure.llm.response_completion import strict_json_loads
from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

MODEL_TOOLS = ModelToolContract(XIAOX_TOOL_NAMES)
_WORKSPACE_TOOLS = ModelToolContract(XIAOX_TOOL_NAMES, workspace=True)


def run_model_tools(metadata: dict):
    return _WORKSPACE_TOOLS if (metadata.get("runtime_config") or {}).get("native_workspace") is True else MODEL_TOOLS


class ModelGatewayContractError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ModelOutputItemError(ValueError):
    def __init__(self, reason: str, **fields: str | None) -> None:
        super().__init__("Model output item did not match the controlled response contract")
        self.diagnostic = {"reason": reason, **fields}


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


def _validate_output_item(item: Any, tools=MODEL_TOOLS) -> None:
    tools.validate_item(item, _item_error)


def _validate_model_output(response: Any, tools=MODEL_TOOLS) -> None:
    tools.validate_response(response, _item_error, _function_arguments, ModelGatewayContractError)


def _function_arguments(raw: Any) -> str:
    """Validate the encoded argument object before the SDK can execute it."""
    try:
        parsed = strict_json_loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        parsed = None
    if not isinstance(parsed, dict):
        raise ModelGatewayContractError("model_tool_arguments_invalid", "Expected a JSON object")
    return canonical_digest(parsed)


def _validated_tool_frames(
    frames: list[bytes], response: dict[str, Any], *, decode=strict_json_loads, tools=MODEL_TOOLS
) -> list[bytes]:
    """Only release original SDK frames whose tool facts match the final snapshot."""
    conflict = ModelGatewayContractError(
        "model_tool_stream_conflict", "Streamed tool facts conflict with the final response"
    )
    return tools.validate_frames(frames, response, decode, _function_arguments, conflict)
