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


class EmptySupportDecision(RuntimeError):
    """The decision-only model returned no visible response."""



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


_DECISION_SCHEMA_NOTE = (
    "\n上面 5 个基础字段之外还必须合并输出 reply_mode、need、public_topic、known_system 到同一个 JSON，不得省略。"
    "整个回复只能是该 JSON 对象本身（首字符 {，末字符 }），不要输出思考过程、寒暄或 <tool_call> 函数调用（你没有工具可直接调用）："
    "reply_mode 必填(chat|public_guide|business_inquiry|needs_help|wait_customer|refused)，"
    "need 必填(public_guide|account|delivery|technical|price|purchase|cooperation|business|none)，"
    "public_topic(download|download_mac|employee_install|employee_visibility|first_use|installation_error|account_login|general)，"
    "known_system(windows_x64|mac_arm64|mac_x64|unknown)。"
)


def _parse_employee_decision(raw: Any) -> dict[str, Any] | None:
    visible = re.sub(r"<think>[\s\S]*?</think>", "", str(raw or "")).strip()
    if "</think>" in visible:
        visible = visible.split("</think>")[-1].strip()
    visible = re.sub(r"^```(?:json)?\s*|\s*```$", "", visible, flags=re.I).strip()
    if re.search(r"<\s*/?\s*(?:tool_call|function_call|function)\b", visible, re.I):
        return None
    greedy = re.search(r"\{[\s\S]*\}", visible)
    candidates = [visible] + ([greedy.group(0)] if greedy else [])
    candidates.extend(m.group(0) for m in reversed(list(re.finditer(r"\{[^{}]*\}", visible))))
    for text in candidates:
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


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
        client = PersonaLlmClient(temperature=0.1, max_tokens=None)
        with (
            request_llm_mode("normal"),
            llm_client_factory_scope(lambda: create_modstore_openai_client_from_request(request)),
        ):
            res = await asyncio.wait_for(client.chat_completion(messages), timeout=90)
        choices = (res or {}).get("choices") or [] if isinstance(res, dict) else []
        text = str(((choices[0].get("message") or {}) if choices else {}).get("content") or "").strip()
        if not text:
            raise EmptySupportDecision("用户客服模型未返回文本")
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
    received_event: str = "",
) -> dict[str, Any] | None:
    """用户客服员工接管匹配到的微信私聊/指定群聊；未接管返回 None 交由原路由处理。"""
    is_grp = bool(is_group)
    if not match_wechat_target(contact, is_grp):
        return None
    label = clean_contact(contact) or ("群聊" if is_grp else "对方")
    uid = int(context.get("user_id") or 0)
    help_state = ""
    help_reason = ""
    reviewed_reuse = False
    from app.application.support_employee_origin import (
        PUBLIC_SUPPORT_QUERIES,
        admit_support_employee_origin,
        bind_current_support_query,
        settle_support_employee_origin,
        take_over_support,
    )

    origin = admit_support_employee_origin(request, context, received_event=received_event, message=message)
    if origin.state in {"duplicate", "conflict"}:
        return {"action": "skip", "reason": "原客服接待事件已受理或身份冲突，避免重复回复"}
    try:
        normal_llm = _wechat_llm_caller(request)

        async def employee_llm(system: str, prompt: str) -> str:
            nonlocal help_state, help_reason, reviewed_reuse, origin
            help_state = "decision_pending"
            raw = await normal_llm(
                system + "\n本轮仅可选择状态 reply_mode=chat|public_guide|business_inquiry|needs_help|wait_customer|refused。需要资料或缺能力就 handoff=true；"
                "真实客服业务咨询（consult/support/demand）若无来源或执行回执必须由小X协助，不得假称已发包/将代发。"
                "缺什么可说明 need=public_guide|account|delivery|technical|price|purchase|cooperation|business|none；若需要澄清，next_question=os|chip|stage|package_type|employee_visibility|error|none，"
                "known_system=windows_x64|mac_arm64|mac_x64|unknown；public_topic=download|download_mac|employee_install|employee_visibility|first_use|installation_error|account_login|general。"
                "只有确实询问公开安装、下载、登录、使用等问题，才选择 public_guide 或 needs_help+need=public_guide。其他报价、购买、合作、企业需求选择 business_inquiry/needs_help，business_question=price|purchase|cooperation|requirements|product|timeline|none，不可套安装指引。公开资料协助只传选定的公共主题，不传客户原文或身份。日常闲聊 chat_kind=greeting|thanks|acknowledge，不能用闲聊承诺业务操作。"
                "已经明确等待客户/拒绝时使用 wait_customer/refused，不催促、不重发。",
                prompt + _DECISION_SCHEMA_NOTE,
            )
            # Use structured employee intent as a request, never as authentication
            # or proof of completed work. The vendor package keeps original dedupe,
            # interval and final response transaction around this callback.
            if not str(raw or "").strip():
                raise EmptySupportDecision("用户客服模型未返回文本")
            help_state = ""
            obj = _parse_employee_decision(raw)
            if obj is None or (is_grp and type(obj.get("should_reply")) is not bool):
                help_state = "decision_unverified"
                return json.dumps({"should_reply": False, "reply": ""})
            if obj.get("should_reply") is False or str(obj.get("should_reply")).lower() == "false":
                return json.dumps({"should_reply": False, "reply": ""})
            intent = str(obj.get("intent") or "")
            mode = obj.get("reply_mode")
            if mode in {"wait_customer", "refused"}:
                help_state = str(mode)
                return json.dumps({"should_reply": True, "reply": "好的，按您安排。有需要再告诉我。", "intent": "chat", "handoff": False}, ensure_ascii=False)
            # The signed IM core falls back to the incoming text for an empty
            # handoff summary. Only project host-owned labels, never model prose.
            def pending(kind: Any, answer: str, category: str = "support") -> str:
                nonlocal help_reason
                topics = {
                    "account": "账号归属与权限", "delivery": "交付回执", "technical": "故障复现与诊断",
                    "ticket": "工单进度", "complaint": "投诉处理记录", "price": "方案报价",
                    "purchase": "购买入口与权益", "cooperation": "合作条件", "product": "产品能力",
                    "requirements": "需求范围", "timeline": "交付工期", "business": "业务范围",
                }
                help_reason = kind if isinstance(kind, str) and kind in topics else "business"
                return json.dumps({"should_reply": True, "reply": answer, "intent": category,
                                   "handoff": True, "summary": "待核：" + topics[help_reason]}, ensure_ascii=False)

            need = obj.get("need")
            if not isinstance(need, str):
                need = "business" if need is not None else ""
            if intent not in {"consult", "support", "demand"}:
                if obj.get("handoff") is True or intent in {"ticket", "complaint"} or mode == "needs_help":
                    help_state = "customer_scope_required"
                    return pending(intent if intent in {"ticket", "complaint"} else need,
                                   "这项需要在正式售后核对原企业账号和工单或交付回执，目前不能确认已处理。")
                if intent == "chat" and mode == "chat":
                    # A model's chat label is NOT business evidence. The only
                    # releasable chat output is a host-owned non-action message.
                    # A misclassified delivery confirmation must not become a
                    # false claim of completed work or an outbound promise.
                    chat = {"greeting": "您好，有什么需要我帮您？", "thanks": "不客气。",
                            "acknowledge": "好的，有需要再告诉我。"}
                    reply = chat.get(obj.get("chat_kind"))
                    if reply is None:
                        help_state = "decision_unverified"
                        reply = "目前没有核实到相关业务回执。您具体想确认哪一步？"
                    return json.dumps({"should_reply": True, "reply": reply, "intent": "chat", "handoff": False}, ensure_ascii=False)
                return json.dumps({"should_reply": False, "reply": ""})
            if need in {"account", "delivery", "technical"}:
                help_state = "customer_scope_required"
                return pending(need, "这项需要在正式售后核对企业账号、交付记录或故障回执，目前不能确认处理完成。")
            # The public guide is an optional business capability, not the
            # universal owner of all customer questions. Do not manufacture a
            # verified installation outcome for pricing, purchasing, partnership
            # or an unclear business request. The original role keeps a pending
            # request and can ask one appropriate non-action clarifying question.
            public_requested = mode == "public_guide" or (need == "public_guide" and mode in {"needs_help", None})
            if (not public_requested or need not in {"", "none", "public_guide"}
                    or obj.get("business_question") not in (None, "", "none")):
                help_state = "business_scope_required"
                kind = obj.get("business_question")
                if need in {"price", "purchase", "cooperation"}:
                    kind = need
                choices = {
                    "price": "您想了解主程序、试用方案，还是定制员工的价格？实际报价需要按对应方案核实。",
                    "purchase": "您准备购买哪种方案或员工？我需要核实对应的正式购买入口和权益。",
                    "cooperation": "您希望哪种业务或生态合作？方便说明合作目标和已有资源吗？",
                    "requirements": "您希望先解决哪一项业务问题？",
                    "product": "您想了解哪个产品或员工的能力？",
                    "timeline": "您希望什么时候开始、需要完成什么工作？",
                }
                if not isinstance(kind, str) or kind not in choices:
                    kind = "business"
                return pending(kind, choices.get(kind, "您具体想确认哪项业务或服务？这项还需要核实。"), intent)
            from app.application.support_runtime_help import request_public_support_help
            # Public handoff passes only a fixed host-owned topic; the original
            # model's message stays within its existing reception path.
            topic = obj.get("public_topic")
            if not isinstance(topic, str) or topic not in PUBLIC_SUPPORT_QUERIES:
                topic = "general"
            if topic in {"download", "download_mac"}:
                topic = {"windows_x64":"download_windows", "mac_arm64":"download_mac_arm64",
                         "mac_x64":"download_mac_x64"}.get(obj.get("known_system"), topic)
            query = PUBLIC_SUPPORT_QUERIES[topic]

            def public_reply(reply: str) -> str:
                return json.dumps({"should_reply": True, "reply": reply, "intent": "support",
                                   "handoff": not reviewed_reuse,
                                   "summary": "" if reviewed_reuse else "待核：" + query}, ensure_ascii=False)

            try:
                projected = bind_current_support_query(origin, context, query)
                if projected is None:
                    help_result = {"state": "pending", "reason": "original_public_topic_unbound"}
                else:
                    origin = projected
                    help_result = await request_public_support_help(context, received_event=received_event, message=query,
                        intent=intent, handoff=True, needs_evidence=True,
                        origin_run_id=origin.run_id, origin_correlation_id=origin.correlation_id)
            except Exception:  # noqa: BLE001 - uncertain original read is not a new request
                logger.warning("原客服公开资料协助执行未核验")
                help_result = {"state": "pending", "reason": "original_execution_not_verified"}
            help_state = help_result.get("state") or "pending"
            help_reason = str(help_result.get("reason") or "")
            reviewed_reuse = help_result.get("reviewed_reuse") is True
            questions = {"os": "您的电脑是 Windows 还是 Mac？", "chip": "您的 Mac 是 Apple 芯片还是 Intel？",
                         "stage": "您安装到哪一步了？", "package_type": "您要装主程序还是员工包？",
                         "employee_visibility": "您在员工目录能看到对应员工吗？", "error": "请发报错原文，隐藏敏感信息。"}
            question_kind = obj.get("next_question")
            if obj.get("known_system") in {"windows_x64", "mac_arm64", "mac_x64"} and question_kind in {"os", "chip"}:
                question_kind = "none"
            question = questions.get(question_kind, "")
            reply = "目前未核实到正式下载或交付回执，请以官方下载 https://xiu-ci.com/download 为准。" + question
            if help_state == "guide_verified":
                receipt = help_result["receipt"]
                row = receipt["data"]["sources"][0]
                release = receipt["data"].get("public_release") or {}
                link = row["source_url"]
                limit = 105 if is_grp else 135
                # For the typed public question, select complete facts from the
                # exact verified source (never truncate a step or claim a send).
                public_steps = {
                    "employee_install": ("先登录购买时的企业账号。", "将已收到的正式签名.xcemp拖入XCAGI窗口，确认安装。", "安装后在员工目录核对版本并打开员工。"),
                    "employee_visibility": ("确认同一台电脑和企业账号，刷新员工目录，核对姓名和版本。", "不重复购买或重装。"),
                    "first_use": ("在员工目录核对版本并打开员工。", "首次用样例预演并核对草稿，不确认写入真实账目。"),
                    "installation_error": ("安装报错时请提供设备和错误原文，隐藏敏感信息。",),
                    "account_login": ("启动后用购买时的企业账号登录。",),
                }.get(topic)
                if public_steps and all(step in row["text"] for step in public_steps):
                    # Non-platform guide steps don't ask a known-irrelevant OS.
                    if question_kind in {"os", "chip"}:
                        question = ""
                    lead = "".join(public_steps)
                    suffix = f" {link}。"
                    reply = lead + suffix if len(lead + suffix) <= limit else lead
                    if question and len(reply + question) <= limit:
                        reply += question
                    return public_reply(reply)
                # A platform hint selects only an actually verified public installer.
                installer = (release.get("installers") or {}).get(obj.get("known_system")) if row["source_url"].endswith("/download") else None
                if installer and release.get("status") == "verified_public_download_manifest":
                    direct = f"官网{release['version']}安装包：{installer['url']}"
                    if len(direct) <= limit:
                        reply = direct + (question if len(direct + question) <= limit else "")
                    else:
                        reply = f"官网当前{release['version']}：{link}。" + question
                else:
                    suffix = f" {link}。" + question
                    # Include only complete sentences that fit, no broken URL or invented version.
                    parts = re.split(r"(?<=[。！？])", str(row["text"]))
                    lead = ""
                    for part in parts:
                        if len(lead + part + suffix) > limit:
                            break
                        lead += part
                    reply = (lead or "已核实官方公开说明。") + suffix
            return public_reply(reply)

        out = await _cs_module().handle_im_turn(
            uid,
            "wechat",
            "group" if is_grp else "private",
            label,
            message,
            list(history or []),
            employee_llm,
            thread_key=label,
            max_chars=105 if is_grp else 135,
        )
        settled = settle_support_employee_origin(origin, context, {**out, "_support_review": help_state})
    except Exception as exc:  # noqa: BLE001 - 已接管但结果不明，不回退到另一个执行链
        out = {"action": "skip", "reason": "客服处理异常，本轮不发送未核验回复"}
        if help_state == "decision_pending" and isinstance(exc, (TimeoutError, EmptySupportDecision)):
            help_state = "decision_timeout" if isinstance(exc, TimeoutError) else "decision_unavailable"
        else:
            help_state = "unknown"
        if is_grp and help_state == "decision_unavailable":
            # Without a decision we cannot tell whether this group message
            # was even addressed to客服. Do not turn group noise into tickets.
            help_state = "unknown"
        settled = settle_support_employee_origin(origin, context, {"_support_review": help_state})
        logger.warning("用户客服微信原接待处理未核验")
    review = {}
    if settled and help_state in ("customer_scope_required", "business_scope_required", "decision_timeout", "decision_unavailable"):
        try:
            review["support_review"] = await take_over_support(context, origin.run_id)
        except Exception:
            logger.warning("客服接管须核对原任务，禁止重放")
            review["support_review"] = "reconcile"
    if out.get("action") == "reply" and str(out.get("reply") or "").strip():
        result = {"action": "reply", "reply": str(out["reply"]).strip(), "cs_employee": True}
        if help_state:
            result["support_help_state"] = help_state
        if reviewed_reuse:
            result["support_reviewed_reuse"] = True
        if help_reason:
            result["support_help_reason"] = help_reason
        return {**result, **review}
    return {"action": "skip", "reason": str(out.get("reason") or "用户客服判断本轮无需回复"), **review}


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
