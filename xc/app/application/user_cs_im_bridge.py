"""把本机微信/抖音私信与指定微信群接入「用户客服员工」（user-customer-service-officer）。

不新增 HTTP 路由，只做宿主到员工包的进程内桥接；回复外发仍由各自既有已验证的发送与读回链路完成。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

_CS_EMPLOYEE_ID = "user-customer-service-officer"
_CS_MODULE: Any = None


def _cs_module() -> Any:
    global _CS_MODULE
    if _CS_MODULE is not None:
        return _CS_MODULE
    from app.application.employee_runtime.loader import resolve_pack_dir

    pdir = resolve_pack_dir(_CS_EMPLOYEE_ID)
    if not pdir:
        raise RuntimeError(f"{_CS_EMPLOYEE_ID} 员工包未找到")
    module_path = pdir / "backend" / "employees" / "user_customer_service_officer.py"
    spec = importlib.util.spec_from_file_location("_xcagi_pack_user_cs_officer", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载用户客服员工运行模块")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _CS_MODULE = mod
    return _CS_MODULE


def load_im_config() -> dict[str, Any]:
    try:
        return dict(_cs_module().im_config())
    except Exception as exc:  # noqa: BLE001 - 包未就绪时不阻塞原接待链路
        logger.warning("用户客服 IM 配置读取失败：%s", str(exc)[:80])
        return {"enabled": False}


def clean_contact(title: str) -> str:
    text = re.sub(r"\s*[（(]\s*\d+\s*[）)]\s*$", "", str(title or "").strip()).strip()
    return re.sub(r"(\.\.\.|…)+\s*$", "", text).strip()


def looks_like_group(contact: str) -> bool:
    return "群" in clean_contact(contact)


def _data_dir() -> Path:
    explicit = os.environ.get("XCAGI_DATA_DIR") or os.environ.get("XCAGI_DESKTOP_USER_DATA_DIR") or os.environ.get("XCAGI_DESKTOP_DATA_DIR")
    return Path(explicit).expanduser() if explicit else Path.home() / ".xcagi"


def read_wechat_allowlist() -> list[str]:
    try:
        raw = json.loads((_data_dir() / "wechat-allowlist.json").read_text(encoding="utf-8"))
        return [str(x).strip() for x in raw if str(x).strip()][:50] if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


def is_explicit_wechat_contact(contact: str) -> bool:
    try:
        return bool(_cs_module().is_explicit_im_contact(str(contact or "")))
    except Exception as exc:  # noqa: BLE001
        logger.warning("用户客服微信专属名单读取跳过：%s", str(exc)[:80])
        return False


def match_wechat_target(contact: str, is_group: bool) -> bool:
    try:
        mod = _cs_module()
        in_allow = bool(mod.im_name_matches(contact, read_wechat_allowlist()))
        return bool(mod.match_im_target(str(contact or ""), bool(is_group), in_allow=in_allow))
    except Exception as exc:  # noqa: BLE001
        logger.warning("用户客服微信目标匹配跳过：%s", str(exc)[:80])
        return False


def _wechat_llm_caller(request: Any) -> Callable[[str, str], Awaitable[str]]:
    from app.domain.shared_services.conversation.modstore_adapter import (
        create_modstore_openai_client_from_request,
    )
    from app.infrastructure.llm.client import llm_client_factory_scope, request_llm_mode
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    async def _call(system_prompt: str, user_prompt: str) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        client = PersonaLlmClient(temperature=0.35, max_tokens=None)
        with (
            request_llm_mode("normal"),
            llm_client_factory_scope(lambda: create_modstore_openai_client_from_request(request)),
        ):
            res = await asyncio.wait_for(client.chat_completion(messages), timeout=90)
        choices = (res or {}).get("choices") or [] if isinstance(res, dict) else []
        text = str(((choices[0].get("message") or {}) if choices else {}).get("content") or "").strip()
        if not text:
            raise RuntimeError("用户客服模型未返回文本")
        return text

    return _call


async def reply_wechat(
    request: Any,
    context: dict[str, Any],
    *,
    contact: str,
    message: str,
    history: list[str],
    is_group: bool,
) -> dict[str, Any] | None:
    """用户客服员工接管匹配到的微信私聊/指定群聊；未接管返回 None 交由原路由处理。"""
    is_grp = bool(is_group)
    if not match_wechat_target(contact, is_grp):
        return None
    label = clean_contact(contact) or ("群聊" if is_grp else "对方")
    uid = int(context.get("user_id") or 0)
    try:
        out = await _cs_module().handle_im_turn(
            uid,
            "wechat",
            "group" if is_grp else "private",
            label,
            message,
            list(history or []),
            _wechat_llm_caller(request),
            thread_key=label,
            max_chars=105 if is_grp else 135,
        )
    except Exception as exc:  # noqa: BLE001 - 私聊可回退原链路，群聊不冒险兜底乱发
        logger.warning("用户客服微信处理异常 contact=%s error=%s", label[:30], str(exc)[:80])
        if is_grp:
            return {"action": "skip", "reason": "客服处理异常，本轮不在群内回复"}
        return None
    if out.get("action") == "reply" and str(out.get("reply") or "").strip():
        return {"action": "reply", "reply": str(out["reply"]).strip(), "cs_employee": True}
    return {"action": "skip", "reason": str(out.get("reason") or "用户客服判断本轮无需回复")}


async def reply_douyin(
    context: dict[str, Any],
    channel: str,
    guest: str,
    message: str,
    history_pairs: list[Any],
    *,
    llm: Callable[[str, str], Awaitable[str]],
) -> str | None:
    """抖音粉丝（fan）/仅聊天好友（guest）私信由用户客服员工回复；dm（本人指令）不进入。"""
    if channel not in ("fan", "guest"):
        return None
    cfg = load_im_config()
    flag = "douyin_fan_dm" if channel == "fan" else "douyin_guest_dm"
    if not cfg.get("enabled") or not cfg.get("auto_reply_enabled") or not cfg.get(flag, True):
        return None
    label = "抖音粉丝" if channel == "fan" else "抖音好友"
    history: list[str] = []
    for pair in (history_pairs or [])[-5:]:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            history.append(f"对方：{str(pair[0])[:200]}\n客服：{str(pair[1])[:200]}")
        elif pair:
            history.append(str(pair)[:300])
    try:
        out = await _cs_module().handle_im_turn(
            int(context.get("user_id") or 0),
            "douyin",
            "private",
            label,
            message,
            history,
            llm,
            thread_key=str(guest or label),
            max_chars=180 if channel == "fan" else 65,
        )
    except Exception as exc:  # noqa: BLE001 - 失败回退原抖音回复链路
        logger.warning("用户客服抖音处理异常 channel=%s error=%s", channel, str(exc)[:80])
        return None
    text = str(out.get("reply") or "").strip()
    if out.get("action") == "reply" and text:
        return text
    return None
