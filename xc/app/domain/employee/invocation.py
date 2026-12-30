"""Employee business input and the trusted origin of each collaboration request."""

from typing import Any

from xcagi_core import tool_context_fields

_SURFACE = ("invoke_mode", "source", "client_surface")
_HOST_TRANSPORT = frozenset((*_SURFACE, "mode", "root_employee_id", "skip_collaboration", "upstream_outputs"))


def employee_business_input(data: dict[str, Any]) -> dict[str, Any]:
    return tool_context_fields(data, _HOST_TRANSPORT)


def collaboration_origin(root: str) -> dict[str, str]:
    return {
        "invoke_mode": "collaboration_context",
        "source": "employee_collaboration",
        "client_surface": "employee_runtime",
        "root_employee_id": root,
    }


def collaboration_input(context: dict[str, Any], fallback: str = "") -> dict[str, Any]:
    outputs = context.get("node_outputs")
    return {
        **collaboration_origin(str(context.get("employee_id") or fallback)),
        "upstream_outputs": dict(outputs) if isinstance(outputs, dict) else {},
        "skip_collaboration": True,
    }


def employee_invocation(data: dict[str, Any], context: dict[str, Any], employee_id: str) -> dict[str, Any]:
    """Only host context can select the caller surface or provide upstream results."""
    payload = employee_business_input(data)
    for key in _SURFACE:
        if context.get(key):
            payload[key] = context[key]
    if context.get("employee_collaboration_run") is True:
        payload.update(collaboration_input(context, employee_id))
    elif context.get("employee_collaboration_skip") is True:
        payload["skip_collaboration"] = True
    return payload
