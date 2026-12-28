"""Shared runner for the user customer-service employee pack."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.mod_sdk.employee_tools.customer_service import (
    registered_employee_path,
    support_policy,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.mod_sdk.employee_tools.customer_service import SupportTurn

logger = logging.getLogger(__name__)

EMPLOYEE_MOD_ID = support_policy.EMPLOYEE_ID
EMPLOYEE_STEM = "user_customer_service_officer"


def _resolve_employee_mod_path() -> str:
    try:
        mod_path = registered_employee_path()
        if mod_path and os.path.isdir(mod_path):
            return str(mod_path)
    except (ImportError, AttributeError, OSError):
        logger.debug("user-cs employee registry lookup failed", exc_info=True)

    repo_guess = Path(__file__).resolve().parents[3] / "mods" / "_employees" / EMPLOYEE_MOD_ID
    if repo_guess.is_dir():
        return str(repo_guess)
    return ""


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value) or hasattr(value, "__await__"):
        return await value
    return value


def _load_employee():
    from app.mod_sdk.mods_bus import import_mod_backend_py

    mod_path = _resolve_employee_mod_path()
    if not mod_path:
        return None
    return import_mod_backend_py(mod_path, EMPLOYEE_MOD_ID, f"employees/{EMPLOYEE_STEM}")


async def serve_customer_turn(turn: SupportTurn) -> dict[str, Any]:
    """Expose only current-message operations to the dedicated employee."""
    from app.mod_sdk.employee_specialized_tools import handle_specialized
    from app.mod_sdk.employee_tools.customer_service import SUPPORT_TOOLS

    async def invoke(tool: str) -> bool:
        if tool not in SUPPORT_TOOLS:
            raise ValueError("非客服工具")
        receipt = await handle_specialized(
            EMPLOYEE_MOD_ID, {"tool": tool}, {"_support_turn": turn}
        )
        if receipt.get("ok") is not True:
            raise ValueError("客服工具执行失败")
        return receipt["terminal"]

    employee = _load_employee()
    serve = getattr(employee, "serve_turn", None)
    if not callable(serve):
        raise ValueError("用户客服员工未安装或版本不支持实时接待")
    await serve(invoke)
    if turn.result is None:
        raise ValueError("用户客服员工没有返回处理结果")
    return turn.result


async def draft_customer_reply_with_employee(
    *, text: str, history: list[dict[str, Any]], knowledge_prompt: str, llm: Any
) -> dict[str, Any]:
    """Load the user-customer-service-officer pack to draft software CS replies."""
    employee = _load_employee()
    method = getattr(employee, "draft_customer_reply", None) if employee else None
    if not callable(method):
        raise ValueError(f"{EMPLOYEE_MOD_ID} 未安装统一回复能力")
    return await method(text=text, history=history, knowledge_prompt=knowledge_prompt, llm=llm)


async def run_user_cs_employee(payload: dict[str, Any]) -> dict[str, Any]:
    """Run the same employee pack used by the enterprise customer-service bridge."""

    try:
        employee = _load_employee()
        run = getattr(employee, "run", None) if employee else None
        if callable(run):
            out = await _maybe_await(run(payload or {}, {}))
            return {"success": True, "data": out}
    except RECOVERABLE_ERRORS as exc:
        logger.exception("user-cs employee run failed")
        return {
            "success": False,
            "error": str(exc)[:500],
            "data": {"ok": False, "error": str(exc)[:500]},
        }

    return {
        "success": False,
        "error": "user-customer-service-officer 未安装",
        "data": {
            "ok": False,
            "error": "请确认 mods/_employees/user-customer-service-officer 已安装并在岗",
        },
    }
