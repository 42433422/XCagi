"""Douyin reception tools for MCP and operation_call, executed by the desktop host."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from typing import Any

SLUG = r"[\w-]{16,128}"
_PROFILE_RE = re.compile(r"^https://www\.douyin\.com/user/([\w-]{16,128})/?(?:[?#].*)?$")
_ACTION_META = {
    "status": ("查询抖音接待运行状态、接待号、绑定好友与连接数。", "low", True, True),
    "start": ("开启本机常驻抖音接待（离开管理端页面或收起面板后继续接待）。", "low", True, False),
    "stop": ("停止抖音常驻接待并关闭接待窗口。", "low", True, False),
    "send": ("用接待号向仅聊天好友或本人私信会话发送一条文本消息。", "medium", False, False),
    "contacts": ("查询或按主页链接/sec_uid 增删抖音仅聊天好友名单。", "low", True, False),
    "follow": ("关注或查询一个抖音账号（复用已签名的抖音关注执行器）。", "medium", False, False),
}

DOUYIN_TOOLS: list[dict[str, Any]] = [
    {
        "name": "douyin_status",
        "description": _ACTION_META["status"][0],
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "douyin_start",
        "description": _ACTION_META["start"][0],
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["new", "unreplied", "latest"],
                    "description": "new=仅接待新消息（默认），unreplied=同时处理未回复来信，latest=只补最新私信",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "douyin_stop",
        "description": _ACTION_META["stop"][0],
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "douyin_send",
        "description": _ACTION_META["send"][0],
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 240, "description": "要发送的文本（1-240字）"},
                "guest": {"type": "string", "description": "仅聊天好友 sec_uid 或主页链接；留空则发往本人私信会话"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "douyin_contacts",
        "description": _ACTION_META["contacts"][0],
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["list", "add", "remove"], "description": "默认 list"},
                "target": {"type": "string", "description": "单个好友 sec_uid 或 https://www.douyin.com/user/… 链接"},
                "targets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 50,
                    "description": "批量 sec_uid 或主页链接",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "douyin_follow",
        "description": _ACTION_META["follow"][0] + " 默认只查询(check=true)；实际关注需 check=false 且 confirm=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["profile", "number", "name", "fan"]},
                "target": {"type": "string", "minLength": 1, "maxLength": 300, "description": "主页链接、抖音号或昵称"},
                "check": {"type": "boolean", "description": "true=只查询不点击（默认）"},
                "confirm": {"type": "boolean", "description": "check=false 时必须显式传 true 才执行关注点击"},
            },
            "required": ["kind", "target"],
            "additionalProperties": False,
        },
    },
]

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"success": {"type": "boolean"}, "message": {"type": "string"}},
    "required": ["success"],
    "additionalProperties": True,
}
DOUYIN_WORKFLOW: dict[str, Any] = {
    "description": "抖音接待与仅聊天好友工具（本机桌面执行）",
    "actions": {
        action: {
            "description": desc,
            "risk": risk,
            "idempotent": idem,
            "read_only": read_only,
            "permission": "",
            "input_schema": next(t["inputSchema"] for t in DOUYIN_TOOLS if t["name"] == f"douyin_{action}"),
            "output_schema": _OUTPUT_SCHEMA,
            "timeout_seconds": 90,
            "required_params": list(
                next(t["inputSchema"] for t in DOUYIN_TOOLS if t["name"] == f"douyin_{action}")
                .get("required", [])
            ),
        }
        for action, (desc, risk, idem, read_only) in _ACTION_META.items()
    },
}

_lock = threading.Lock()
_waiters: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future]] = {}
_calls: dict[str, dict[str, Any]] = {}


def _host_key() -> bytes:
    from app.application.desktop_consent import _host_key as key

    return key()


def _sign(payload: str, *, result: bool = False) -> str:
    tag = "xcagi-douyin-tool-result-v1:" if result else "xcagi-douyin-tool-v1:"
    return hmac.new(_host_key(), (tag + payload).encode(), hashlib.sha256).hexdigest()


def _offer(key: str, future: asyncio.Future, call_id: str, message: dict[str, Any]) -> None:
    if future.done() or call_id not in _calls:
        call = _calls.pop(call_id, None)
        if call is not None:
            call["box"]["result"] = {
                "success": False,
                "code": "DESKTOP_OFFLINE",
                "message": "桌面抖音通道未接收指令，未执行。",
            }
            call["done"].set()
        return
    future.set_result(message)


def _slugs(params: dict[str, Any]) -> list[str]:
    raw = [params.get("target"), *(params.get("targets") or [])]
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        match = _PROFILE_RE.match(text)
        slug = match.group(1) if match else text
        if not re.fullmatch(SLUG, slug, re.ASCII):
            raise ValueError(f"无效的好友标识：{text[:60]}")
        if slug not in out:
            out.append(slug)
    return out


def _dispatch_sync(binding: str, tool: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    deadline = time.monotonic() + 3.0
    while True:
        with _lock:
            entry = _waiters.get(binding)
            if entry is not None and not entry[1].done() and _host_key():
                loop, future = entry
                call_id = secrets.token_hex(16)
                call = {"binding": binding, "done": threading.Event(), "box": {}}
                _calls[call_id] = call
                payload = json.dumps(
                    {"id": call_id, "tool": tool, "params": params, "issued": int(time.time() * 1000)},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                message = {"action": "douyin_tool", "id": call_id, "payload": payload, "signature": _sign(payload)}
                loop.call_soon_threadsafe(_offer, binding, future, call_id, message)
                break
        # 长轮询交接有数百毫秒空档，最多等 3 秒桥接后再判定通道离线。
        if time.monotonic() >= deadline:
            return {
                "success": False,
                "code": "DESKTOP_OFFLINE",
                "message": "桌面抖音工具通道未连接，请在本机桌面端登录并保持桌面应用运行。",
            }
        time.sleep(0.05)
    if not call["done"].wait(timeout):
        with _lock:
            _calls.pop(call_id, None)
        return {
            "success": False,
            "code": "TOOL_TIMEOUT",
            "requires_reconciliation": tool in {"send", "follow"},
            "message": "抖音工具执行超时，结果未确认，请先调用 douyin_status 核对，勿直接重发。",
        }
    with _lock:
        _calls.pop(call_id, None)
    result = call["box"].get("result") or {"success": False, "message": "抖音工具未返回结果"}
    result.pop("id", None)
    return result


async def receive_poll(context: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Authenticated desktop main-process long-poll and result callback."""
    from app.application.douyin_reception import account

    if not _host_key():
        raise PermissionError("本机桌面签名密钥不可用")
    _, binding = await asyncio.to_thread(account, context)
    action = str(data.get("action") or "")
    if action == "tool_result":
        raw = str(data.get("result") or "")
        if len(raw) > 200_000 or not hmac.compare_digest(
            _sign(raw, result=True).encode(), str(data.get("signature") or "").encode()
        ):
            raise PermissionError("抖音工具回执签名无效")
        result = json.loads(raw)
        call = _calls.get(str(result.get("id") or ""))
        if call and call["binding"] == binding and not call["done"].is_set():
            call["box"]["result"] = result
            call["done"].set()
        return {"action": "recorded"}
    if action != "tool_wait":
        raise ValueError("未知工具轮询动作")
    loop = asyncio.get_running_loop()
    with _lock:
        if binding in _waiters and not _waiters[binding][1].done():
            return {"action": "busy"}
        future = loop.create_future()
        _waiters[binding] = (loop, future)
    try:
        return await asyncio.wait_for(future, 25)
    except TimeoutError:
        return {"action": "idle"}
    finally:
        with _lock:
            if _waiters.get(binding, (None, None))[1] is future:
                _waiters.pop(binding, None)


def _contacts_tool(scope: tuple[str, ...], binding: str, params: dict[str, Any]) -> dict[str, Any]:
    from app.domain.shared_services import kellai_binding_store as wallet

    op = str(params.get("operation") or "list").strip() or "list"
    if op not in {"list", "add", "remove"}:
        return {"success": False, "message": "operation 仅支持 list / add / remove"}
    slugs = _slugs(params)
    if op != "list" and not slugs:
        return {"success": False, "message": "请提供好友 sec_uid 或抖音主页链接（可用 targets 批量传入）。"}
    try:
        if op != "list":
            wallet.chat_contacts(scope, binding, op, slugs)
    except ValueError as exc:
        return {"success": False, "message": f"好友名单未修改：{exc}"}
    saved = wallet.chat_contacts(scope, binding)
    synced = False
    if op != "list":
        ack = _dispatch_sync(binding, "contacts_sync", {}, timeout=8.0)
        synced = ack.get("success") is True
    label = {"list": "当前", "add": "已添加，当前", "remove": "已移除，当前"}[op]
    message = f"{label}共 {len(saved)} 位仅聊天好友（仅回复新私信，不执行工具任务）。"
    if op != "list" and not synced:
        message += " 桌面接待未连接，名单已保存，将在下次开启接待时同步到浏览器。"
    return {"success": True, "operation": op, "count": len(saved), "guests": saved, "synced": synced, "message": message}


def run_tool_sync(action: str, params: dict[str, Any] | None, context: dict[str, Any]) -> dict[str, Any]:
    """Execute a Douyin tool with live admin identity; MCP blocking handlers and workflow tools share this."""
    from app.application.douyin_reception import account
    from app.utils.deployment import is_desktop_mode

    params = dict(params or {})
    if not is_desktop_mode():
        return {"success": False, "code": "DESKTOP_ONLY", "message": "抖音工具仅限本机桌面端使用。"}
    try:
        scope, binding = account(context)
    except PermissionError as exc:
        return {"success": False, "code": "PERMISSION_DENIED", "message": str(exc)}
    try:
        if action == "status":
            result = _dispatch_sync(binding, "status", {}, timeout=20.0)
            if result.get("code") == "DESKTOP_OFFLINE":
                from app.domain.shared_services import kellai_binding_store as wallet

                saved = wallet.chat_contacts(scope, binding)
                return {
                    "success": True,
                    "active": False,
                    "listening": False,
                    "desktop_online": False,
                    "count": len(saved),
                    "guests": saved,
                    "message": "桌面抖音工具通道未连接；已读取本机已保存好友名单。",
                }
            return result
        if action == "contacts":
            return _contacts_tool(scope, binding, params)
        if action == "send":
            text = " ".join(str(params.get("text") or "").splitlines()).strip()
            if not text or len(text) > 240:
                return {"success": False, "message": "发送文本需为 1-240 个字符。"}
            guest = str(params.get("guest") or "").strip()
            if guest:
                match = _PROFILE_RE.match(guest)
                guest = match.group(1) if match else guest
                if not re.fullmatch(SLUG, guest, re.ASCII):
                    return {"success": False, "message": "guest 需为有效 sec_uid 或主页链接。"}
            return _dispatch_sync(binding, "send", {"text": text, "guest": guest}, timeout=45.0)
        if action == "start":
            mode = str(params.get("mode") or "new")
            if mode not in {"new", "unreplied", "latest"}:
                return {"success": False, "message": "mode 仅支持 new / unreplied / latest。"}
            return _dispatch_sync(binding, "start", {"mode": mode}, timeout=45.0)
        if action == "stop":
            return _dispatch_sync(binding, "stop", {}, timeout=20.0)
        if action == "follow":
            from app.application.tools import douyin_follow

            kind, target = str(params.get("kind") or ""), str(params.get("target") or "").strip()
            if kind not in {"profile", "number", "name", "fan"} or not target or len(target) > 300:
                return {"success": False, "message": "请提供有效 kind（profile/number/name/fan）与 target。"}
            check = params.get("check") is not False
            if not check and params.get("confirm") is not True:
                return {"success": False, "message": "实际关注会点击页面按钮，请确认后传 check=false 与 confirm=true；或先 check=true 只查询。"}
            fp = json.dumps(
                {
                    "tool": douyin_follow.NAME,
                    "id": secrets.token_hex(16),
                    "scope": binding,
                    "kind": kind,
                    "target": target,
                    "check": check,
                    "issued": int(time.time() * 1000),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            ack = _dispatch_sync(
                binding,
                "follow",
                {"payload": fp, "signature": douyin_follow._sign(fp)},
                timeout=55.0,
            )
            if ack.get("error") or ack.get("action") != "follow_result":
                return {"success": False, "message": str(ack.get("error") or "抖音接待未运行或关注未执行，请先 douyin_start。")}
            raw = str(ack.get("result") or "")
            if not hmac.compare_digest(
                douyin_follow._sign(raw, result=True).encode(), str(ack.get("signature") or "").encode()
            ):
                return {"success": False, "message": "关注回执签名校验失败，结果未确认。"}
            body = json.loads(raw)
            return {"success": body.get("state") not in {"changed", "unknown", "verify", "unavailable"}, **body}
    except (ValueError, KeyError, TypeError) as exc:
        return {"success": False, "message": f"参数或回执无效：{exc}"}
    return {"success": False, "code": "UNKNOWN_TOOL", "message": f"未知抖音工具动作：{action}"}
