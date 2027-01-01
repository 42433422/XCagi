"""Server-owned plan mode: a plan turn may describe work but never perform it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from xcagi_core import dialogue_mode
from xcagi_core import requested_mode_from_text as _requested_mode_from_text
from xcagi_core import requests_execution_turn as requests_execution_turn
from xcagi_core import requests_plan_document as requests_plan_document
from xcagi_core import requests_read_only_turn as requests_read_only_turn

ExecutionMode = Literal["plan", "execute"]

CONTEXT_KEY = "_runtime_execution_mode"
METADATA_KEY = "runtime_execution_mode"
CONVERSATION_KEY = "execution_mode"


class ExecutionModeError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def normalize_mode(value: Any, *, default: ExecutionMode = "execute") -> ExecutionMode:
    if value is None or value == "":
        return default
    return turn_mode("execute", value, "")


def requested_mode_from_text(text: str) -> ExecutionMode | None:
    return _requested_mode_from_text(str(text or ""))


def turn_mode(stored: ExecutionMode, requested: Any, text: str) -> ExecutionMode:
    field = "" if requested is None else requested if isinstance(requested, str) else "invalid"
    result = dialogue_mode(stored, field, str(text or ""))
    if result == "execution_mode_locked":
        raise ExecutionModeError(result, "方案模式只能通过明确的执行操作解除")
    if result == "execution_mode_invalid":
        raise ExecutionModeError(result, "执行模式无效")
    return result


def tighten(current: Any, requested: Any) -> ExecutionMode:
    """A caller may tighten to plan, never release a stored plan by requesting execute."""
    return turn_mode(normalize_mode(current), requested, "")


def is_read_only_call(
    tool_id: str,
    action: str,
    params: dict[str, Any] | None,
    *,
    lookup_spec: Callable[[str, str], Any],
) -> bool:
    if (tool_id, action) == ("elt_import", "preview"):
        return True
    spec = lookup_spec(tool_id, action)
    if spec is None:
        return False
    checker = getattr(spec, "is_read_only_call", None)
    if params is not None and callable(checker):
        try:
            return bool(checker(params))
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
    return bool(spec.read_only)


def deny_reason(
    mode: Any,
    tool_id: str,
    action: str,
    params: dict[str, Any] | None = None,
    *,
    lookup_spec: Callable[[str, str], Any],
) -> str:
    """Return a refusal for plan mode; unknown tools stay blocked, not trusted."""
    if normalize_mode(mode) != "plan":
        return ""
    if is_read_only_call(str(tool_id or ""), str(action or ""), params, lookup_spec=lookup_spec):
        return ""
    return "当前会话处于方案模式，尚未获得执行授权，本轮不得执行业务写入、审批或子任务。"
