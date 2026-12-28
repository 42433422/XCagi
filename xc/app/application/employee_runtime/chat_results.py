"""Classify only the authenticated surface inherited by the employee."""

from typing import Any

from xcagi_core import employee_conversation


def conversation_flags(payload: dict[str, Any]) -> tuple[bool, bool]:
    return employee_conversation(
        str(payload.get("invoke_mode") or payload.get("mode") or ""),
        str(payload.get("source") or payload.get("client_surface") or ""),
        str(payload.get("client_surface") or ""),
    )


def is_interactive_chat_payload(payload: dict[str, Any]) -> bool:
    return conversation_flags(payload)[0]


def is_collaboration_context_payload(payload: dict[str, Any]) -> bool:
    return conversation_flags(payload)[1]
