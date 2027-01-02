"""Capability inventory projection and deterministic/analysis helpers for foreground direct replies."""

from __future__ import annotations

import ast
import logging
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation
from typing import Any, NamedTuple

from app.application.agent_runtime.prompt_registry import get_prompt
from app.domain.task_lifecycle.metric_answer import (
    compute_metric_answer,
    requests_arithmetic,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

from .protocols import Context

_ANALYSIS_SYSTEM_PROMPT = get_prompt("direct_reader_analysis").text
_OPEN_ANALYSIS_RE = re.compile(
    r"原因|建议|方案|诊断|排查|修复|改进|优化|为什么|为何|怎么|如何|分析|解释|评估|总结|风险"
)


def _save_authorized_uploads(message: str, context: Context, media: list[dict], local: bool) -> dict | None:
    """Only an exact local collection command authorizes writing the attached originals."""
    from app.application import media_companion
    from app.application.ai_chat.dialogue_memory import attach_execution_mode

    command = message.strip()
    if command in ("存视频", "保存视频", "收藏视频"):
        kind, save = "video", media_companion.save_videos_from_message
    elif command in ("存表情包", "保存表情包", "收藏表情包", "存图片", "保存图片", "收藏图片", "保存照片"):
        kind, save = "image", media_companion.save_stickers_from_message
    else:
        return None
    receipt = {"kind": kind, "requested": len(media), "saved": 0, "ok": False, "error": ""}
    try:
        if (
            not local or context.get("_runtime_execution_mode", "execute") != "execute"
            or attach_execution_mode(dict(context)) != "execute"
        ):
            receipt["error"] = "需要本机主管理员本人在执行模式下收藏原件。"
        elif any(row.get("analysis_only") or row.get("kind") != kind for row in media):
            receipt["error"] = "预览或混合附件不能作为同类原件收藏。"
        else:
            saved = save([row.get("data_url", "") for row in media], message, owner=media_companion.media_owner(context))
            receipt.update(saved=len(saved), ok=len(saved) == len(media))
            if not receipt["ok"]:
                receipt["error"] = "部分或全部原件未保存，请核对类型、大小和数量。"
    except (RuntimeError, *RECOVERABLE_ERRORS) as exc:
        logging.getLogger(__name__).warning("media storage failed: %s", type(exc).__name__)
        receipt.update(saved=None, error="无法确认原件保存结果，请核对原收藏记录。")
    return receipt


def _capability_summary(context: Context) -> _Inventory | None:
    """Only advertise foreground actions. Runtime tool search owns full discovery."""
    from app.application.capability_catalog import authorized_tool_specs

    try:
        specs = authorized_tool_specs(context, include_aiopen=True)
    except (PermissionError, *RECOVERABLE_ERRORS):
        return None
    modules = {}
    for (tool_id, action), spec in sorted(specs.items()):
        if tool_id.startswith("mod__"):
            modules.setdefault(tool_id, {})[action] = (
                [spec.description, (spec.input_schema or {}).get("required", [])]
                if spec.read_only and spec.risk == "low" else "enterprise"
            )
    return _Inventory(("internet_search", "query") in specs, modules)


class _Inventory(NamedTuple):
    web: bool
    modules: dict[str, dict[str, Any]]

    def matching(self, text):
        text = text.casefold()
        selected = {}
        for tool, actions in self.modules.items():
            aliases = set(tool[5:].removeprefix("xcagi-").split("-")) | {tool}
            for info in actions.values():
                if isinstance(info, list):
                    aliases.update(re.findall(r"[一-鿿]{2,}", info[0].split(" 查询 ")[0]))
            if any(re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", text)
                   for alias in aliases if len(alias) >= 2):
                selected[tool] = actions
        exact = {key: value for key, value in selected.items()
                 if re.search(r"(?<![a-z0-9-])" + re.escape(key[5:]) + r"(?![a-z0-9-])", text)}
        return exact or selected


def _requires_read_answer(message: str) -> bool:
    return requests_arithmetic(message) or bool(_OPEN_ANALYSIS_RE.search(message or ""))


def _deterministic_read_answer(message: str, rows: dict[str, Any]) -> str:
    result = compute_metric_answer(message, rows)
    return result.answer if result else ""


_TOOL_CALL_MARKUP = re.compile(
    r"<\s*/?\s*tool_call\b|<\s*function\s*=|</\s*parameter\s*>", re.IGNORECASE
)
_LOOKUP_PROMISE = re.compile(
    r"我(?:这|现在|马上|立刻|先)?(?:就)?去(?:查|核实|确认)(?![不没无])"
    r"|我(?:帮|替|给)你(?:查|核实|确认)(?![不没无])"
    r"|让我(?:先)?查(?:一下|查)?"
    r"|稍等[，,。.\s]*(?:我|一下)?(?:去)?(?:查|核实|确认)(?![不没无])"
    r"|等我查(?:完|一下)"
    r"|我查(?:一下|查)?再(?:告诉|回复|回)你"
)


def _needs_enterprise(reply: str) -> bool:
    return bool(_TOOL_CALL_MARKUP.search(reply) or _LOOKUP_PROMISE.search(reply))


_TOOL_REF_RE = re.compile(r"(?<![a-zA-Z0-9_])([a-z][a-z0-9_-]{1,60})\.([a-z][a-z0-9_-]{0,60})(?![a-zA-Z0-9_])")
_EXPLICIT_TOOL_INTENT_RE = re.compile(
    r"(?:调用|使用|执行|运行|用一下)\s*(?:一下|个|该|这个)?\s*(?:工具|接口|函数|能力)"
    r"|(?:工具|接口)\s*(?:列表|调用|查询)"
    r"|\b(?:data_catalog|data_query|data_sql)\b"
    r"|\bSQL\s*(?:查询|语句)"
    r"|(?:执行|运行)\s*(?:一条|这段)?\s*SQL\b"
    r"|\bSELECT\b[\s\S]{1,200}?\bFROM\b"
    r"|SQL\s*(?:查询|语句|执行)"
    r"|(?:数据表|数据库表|原始数据表|底层表|全部字段|所有字段|跨表|跨库|其他数据源|所有数据源)"
    r"|(?:查询|查一下|查看|列出|找出).{0,10}(?:数据库|数据表|所有的表|有哪些表|表结构|字段结构)",
    re.IGNORECASE,
)
_CLAIMED_EXEC_RE = re.compile(
    r"(?:已|已经|刚刚|刚才)\s*(?:调用|执行|运行)\s*(?:了)?\s*(?:工具|接口|函数|查询)?\s*[a-zA-Z_][a-zA-Z0-9_.-]*"
    r"|(?:已|已经|刚刚)\s*(?:调用|执行)\s*(?:了)?\s*(?:工具|接口|employee|data_)"
    r"|(?:已|已经)\s*(?:执行|运行)\s*(?:了)?\s*(?:SQL|sql|查询语句)"
    r"|(?:接口|工具|查询)\s*返回了\s*\d+\s*条"
    r"|(?:接口|工具|列表|数据|查询)\S{0,12}(?:已|已经)(?:经)?(?:查询|调用|执行|获取|读取)(?:成功|完成)"
    r"|(?:查询|调用|读取|检索)(?:成功|完成)[，,。:\s]*(?:返回|获取|共(?:有)?|查到|找到)?\s*\d+\s*(?:条|个|项|笔|行)"
    r"|(?:查询|统计|SQL)\s*结果(?:如下|显示|为)"
    r"|返回了\s*\d+\s*(?:条|个|项|笔|行)\s*(?:记录|数据|结果|员工|商品|订单|客户|任务)"
)
_CLAIMED_SUMMARY_NUMBER_RE = re.compile(
    r"(?:共|总计|合计|平均(?:值)?|汇总)[^\n]{0,30}?\d+(?:\.\d+)?\s*(?:行|条|个|笔|项)"
)


def _explicit_tool_refs(text: str) -> list[tuple[str, str]]:
    """提取用户消息里明确点到名的已注册 tool.action 标识。"""
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in _TOOL_REF_RE.finditer(str(text or "")):
        tool, action = match.group(1), match.group(2)
        key = (tool, action)
        if key in seen:
            continue
        seen.add(key)
        try:
            if get_tool_action_spec(tool, action) is not None:
                refs.append(key)
        except (ImportError, ValueError, RuntimeError):
            continue
        if len(refs) >= 5:
            break
    return refs


def _requires_real_tool_turn(text: str) -> bool:
    raw = str(text or "")
    return bool(_explicit_tool_refs(raw) or _EXPLICIT_TOOL_INTENT_RE.search(raw))


def _ungrounded_reply_claim(message: str, reply: str) -> bool:
    """识别纯文本车道里没有实际执行工具却声称已调用/已查出条数的回复。"""
    body = str(reply or "").strip()
    if not body:
        return False
    if _requires_real_tool_turn(message):
        if _CLAIMED_SUMMARY_NUMBER_RE.search(body):
            return True
        if re.search(r"\b[a-z][a-z0-9_-]{1,60}\.[a-z][a-z0-9_-]{0,60}\b", body):
            return True
    elif re.search(r"\b[a-z][a-z0-9_-]{1,60}\.[a-z][a-z0-9_-]{0,60}\b", body) and "调用" in str(message or ""):
        return True
    return bool(_CLAIMED_EXEC_RE.search(body))


_PLACEHOLDER_REPLIES = frozenset(
    {
        "...",
        "…",
        "不超过80字的一句话回复",
        "这里填写真实回复正文",
        "<填写自然回复正文>",
    }
)
_PLACEHOLDER_ONLY = re.compile(r"^[.。…·\s]+$")


def _placeholder_reply(reply: str) -> bool:
    text = reply.strip()
    return not text or text in _PLACEHOLDER_REPLIES or bool(_PLACEHOLDER_ONLY.fullmatch(text))


_MATH_CONTEXT = re.compile(
    r"(商品|客户|订单|交付|库存|销售|任务|文件|文档|表格|平台|数据|统计|查询|查一下|查下|"
    r"这个|那个|这些|那些|上面|下面|刚才|之前|它|它们|其中)"
)
_MATH_RATIO_ZH = re.compile(
    r"^(\d+(?:\.\d+)?)\s*(?:占|是|为)\s*(\d+(?:\.\d+)?)\s*的?\s*(?:百分之(?:多少|几)|百分比|百分数)$"
)
_MATH_DIFF_ZH = re.compile(
    r"^(\d+(?:\.\d+)?)\s*比\s*(\d+(?:\.\d+)?)\s*(多|少|大|小)\s*(?:百分之(?:多少|几)|百分比)$"
)
_MATH_PERCENT_OF = re.compile(
    r"^(\d+(?:\.\d+)?)\s*的\s*(?:百分之\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*%)\s*(?:是多少|是|等于多少|等于|有多少|多少)?$"
)
_MATH_EN = re.compile(
    r"^what\s+percent\s+of\s+(\d+(?:\.\d+)?)\s+is\s+(\d+(?:\.\d+)?)$", re.IGNORECASE
)
_MATH_PREFIX = re.compile(r"^(?:请?(?:帮我)?|麻烦)?(?:计算|算一下|算一算|算算|算)\s*")
_MATH_SUFFIX = re.compile(r"\s*(?:等于多少|等于几|是多少|等于|=)?$")


def _format_decimal(value: Decimal, places: str = "0.01") -> str:
    try:
        text = format(value.quantize(Decimal(places), rounding=ROUND_HALF_UP), "f")
    except InvalidOperation:
        text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _safe_arithmetic(expression: str) -> Decimal | None:
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant,
               ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd)
    try:
        tree = ast.parse(expression, mode="eval")
        if any(not isinstance(node, allowed) for node in ast.walk(tree)):
            return None
        return eval(compile(tree, "<math>", "eval"), {"__builtins__": {}}, {})
    except (SyntaxError, ValueError, TypeError, ArithmeticError, DivisionByZero, InvalidOperation):
        return None


def _simple_math_reply(message: str) -> str | None:
    """Answer self-contained arithmetic/percentage questions without a model or runtime."""
    raw = unicodedata.normalize("NFKC", str(message or "")).strip()
    if not raw or len(raw) > 120 or _MATH_CONTEXT.search(raw):
        return None
    text = raw.rstrip("?？。.!！").strip()
    if match := _MATH_RATIO_ZH.fullmatch(text):
        a, b = Decimal(match[1]), Decimal(match[2])
        if not b:
            return None
        pct = _format_decimal(a / b * 100)
        return f"{_format_decimal(a)} 占 {_format_decimal(b)} 约 {pct}%。"
    if match := _MATH_DIFF_ZH.fullmatch(text):
        a, b, direction = Decimal(match[1]), Decimal(match[2]), match[3]
        if not b:
            return None
        sign = -1 if direction in {"少", "小"} else 1
        pct = _format_decimal((a - b) / b * 100 * sign)
        return f"{_format_decimal(a)} 比 {_format_decimal(b)} {direction}约 {pct}%。"
    if match := _MATH_PERCENT_OF.fullmatch(text):
        a = Decimal(match[1])
        pct = Decimal(match[2] or match[3])
        return f"{_format_decimal(a)} 的 {_format_decimal(pct)}% 是 {_format_decimal(a * pct / 100)}。"
    if match := _MATH_EN.fullmatch(text):
        total, part = Decimal(match[1]), Decimal(match[2])
        if not total:
            return None
        return f"{_format_decimal(part)} is about {_format_decimal(part / total * 100)}% of {_format_decimal(total)}."
    english = re.fullmatch(
        r"calculate\s+([0-9.()+*/\s-]+(?:times[0-9.()+*/\s-]+)?)(?:\s+and reply with digits only)?",
        text, re.I,
    )
    if english:
        text = "计算" + re.sub(r"\btimes\b", "*", english[1], flags=re.I)
    if not (_MATH_PREFIX.match(text) or re.search(r"(?:等于多少|等于几|是多少)$", text)
            or re.search(r"\d\s*[+*×÷]", text)):
        return None
    expression = _MATH_PREFIX.sub("", text)
    expression = _MATH_SUFFIX.sub("", expression).strip().replace("×", "*").replace("÷", "/")
    if not re.fullmatch(r"[0-9+\-*/().\s]+", expression) or not re.search(r"\d", expression):
        return None
    if not re.search(r"[+\-*/]", expression) or "**" in expression or "//" in expression:
        return None
    value = _safe_arithmetic(expression)
    if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
        return None
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        return None
    formatted = _format_decimal(number, "0.0000000001")
    return formatted if english else f"{expression.strip()} = {formatted}。"
