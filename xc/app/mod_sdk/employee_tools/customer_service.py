"""Host-bound customer service tools. No customer IDs or tokens in tool arguments."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .employee_tool_ports import Payload, Tool
from .results import _err, _ok

Operation = Callable[[], Awaitable[Payload | None]]


@dataclass
class SupportTurn:
    """Only the authenticated channel can supply live, single-turn operations."""

    intake: Operation
    status: Operation
    answer: Operation
    result: Payload | None = None
    completed_by: str = ""
    attempted: set[str] = field(default_factory=set)
    running: bool = False


def _tool(name: str) -> Tool:
    async def invoke(params: Payload, ctx: Payload) -> Payload:
        turn = ctx.get("_support_turn")
        if params or not isinstance(turn, SupportTurn):
            return _err("客服工具只接受宿主绑定的当前消息，不接受外部参数")
        if turn.running or turn.result is not None or name in turn.attempted:
            return _err("本轮消息已接手")
        turn.attempted.add(name)
        turn.running = True
        try:
            operation = getattr(turn, name)
            turn.result = await operation()
            if turn.result is not None:
                turn.completed_by = f"cs_{name}"
            return _ok("当前消息已检查", terminal=turn.result is not None)
        finally:
            turn.running = False

    return invoke


SUPPORT_TOOLS = {f"cs_{name}": _tool(name) for name in ("intake", "status", "answer")}
