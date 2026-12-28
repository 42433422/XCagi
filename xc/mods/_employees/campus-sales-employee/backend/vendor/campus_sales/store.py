"""校园业务员持久状态与受控外发队列（按 user_id 隔离，原子写盘）。

安全约束：
- 主动外发目标只能是配置的对接客户（默认「变树」）或老板（默认「泷」），拒绝任意收件人；
- 外发文件只能从交付目录已核实的文件目录（catalog key）解析，路径必须在交付目录内；
- 外部副作用不做盲重试：失败的项置 failed 并留存原因，需显式 retry 才生成新任务；
- 只有我侧回执 ok=True 才写入「我」已发送历史，避免把未送达内容当成已交付。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()

COVER_LABELS = {"name": "姓名", "student_id": "学号", "class_name": "班级", "group": "小组成员", "advisor": "指导教师"}
CORE_COVER_KEYS = ("name", "student_id", "class_name")
MOMENT_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif"}
MOMENT_TARGET = "朋友圈"

FILE_SPECS: list[tuple[str, str, str]] = [
    ("zip", "整套资料压缩包", ""),
    ("report_docx", "实习报告 Word", "report_docx"),
    ("report_pdf", "实习报告 PDF（预览版）", "report_pdf"),
    ("diary_docx", "15天实习日志 Word", "diary_docx"),
    ("diary_pdf", "15天实习日志 PDF", "diary_pdf"),
    ("grade_docx", "成绩评定表 Word", "grade_docx"),
    ("grade_pdf", "成绩评定表 PDF", "grade_pdf"),
    ("calc_xlsx", "计算底稿 Excel", "calc_xlsx"),
    ("division_xlsx", "小组分工与原始资料清单 Excel", "division_xlsx"),
]


def _base_dir() -> Path:
    explicit = (
        os.environ.get("XCAGI_DATA_DIR")
        or os.environ.get("XCAGI_DESKTOP_DATA_DIR")
        or os.environ.get("XCAGI_WORKSPACE_ROOT")
    )
    if explicit:
        return Path(explicit)
    return Path("/tmp") / "xcagi-campus-sales"


def _state_dir(user_id: int) -> Path:
    p = _base_dir() / "campus-sales" / f"u_{int(user_id or 0)}"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _lock(user_id: int) -> threading.RLock:
    key = str(int(user_id or 0))
    with _LOCKS_GUARD:
        if key not in _LOCKS:
            _LOCKS[key] = threading.RLock()
        return _LOCKS[key]


def _default_deliverables_dir(state_dir: Path) -> Path:
    env_dir = str(os.environ.get("XCAGI_CAMPUS_SALES_OUT_DIR") or "").strip()
    if env_dir:
        p = Path(env_dir)
    elif Path("/Users/Shared/XCMAX").is_dir():
        p = Path("/Users/Shared/XCMAX/outputs/校园业务员-变树订单")
    else:
        p = state_dir / "deliverables"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _default_state(user_id: int) -> dict[str, Any]:
    sd = _state_dir(user_id)
    builder = str(os.environ.get("XCAGI_CAMPUS_DOCS_BUILDER") or "/tmp/xc-campus-docs-build")
    return {
        "version": 1,
        "user_id": int(user_id or 0),
        "config": {
            "client_contact": "变树",
            "boss_contact": "泷",
            "boss_aliases": ["泷", "大狗不叫"],
            "proactive_enabled": True,
            "auto_reply_enabled": True,
            "topic": "01",
            "topic_title": "淄博站南广场出站至公交站位导向优化",
            "deliverables_dir": str(_default_deliverables_dir(sd)),
            "builder_dir": builder,
        },
        "cover": {"name": "", "student_id": "", "class_name": "", "group": "", "advisor": ""},
        "requirements": [
            "四份资料：01实习任务书、02实习指导书、03报告封面及提纲模板、04实习日志模板（均在本地已读）",
            "前两个PDF是说明书，后两个是内容与模板；选题从任务书附录A的15个参考选题任选1个（当前选定01题，除非客户/老板明确改）",
            "客户原话：内容二的实地调研与数据整理可运用网上真实专业术语填充；客户希望省 token、一次做完发给他",
            "老板拍板：允许主动发消息/文件给客户与老板；处理中不知道的信息直接询问（业务事实问客户，老板决策请示老板）；让 AI 全权完成并交付",
            "交付物：报告 Word+PDF（严格按03模板，八章+参考文献+附录）、15篇工作日日志（第18/19/20周周一至周五）、成绩评定表 Word、图表与计算底稿、压缩包",
            "封面姓名/学号/班级对方尚未提供，不得编造；收到后补齐重生成并按 学号-姓名-班级 命名压缩包",
        ],
        "facts": [],
        "deliverables": {
            "generated_at": 0.0,
            "cover_key": "",
            "builder_summary": "",
            "last_error": "",
            "running": False,
        },
        "notified": {},
        "inbound_seen": {},
        "history": {},
        "outbox": [],
        "receipts": [],
    }


def _state_path(user_id: int) -> Path:
    return _state_dir(user_id) / "state.json"


def _load_unlocked(user_id: int) -> dict[str, Any]:
    base = _default_state(user_id)
    sp = _state_path(user_id)
    if sp.is_file():
        try:
            saved = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k == "config" and isinstance(v, dict):
                        base["config"].update(v)
                    elif k == "cover" and isinstance(v, dict):
                        base["cover"].update(v)
                    elif k == "deliverables" and isinstance(v, dict):
                        base["deliverables"].update(v)
                    else:
                        base[k] = v
        except (OSError, ValueError):
            backup = sp.with_suffix(f".corrupt-{int(time.time())}.json")
            try:
                shutil.copy2(sp, backup)
            except OSError:
                pass
    if not Path(str(base["config"].get("deliverables_dir") or "")).is_dir():
        base["config"]["deliverables_dir"] = str(_default_deliverables_dir(_state_dir(user_id)))
    return base


def _save_unlocked(user_id: int, state: dict[str, Any]) -> None:
    sp = _state_path(user_id)
    tmp = sp.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}.json")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, sp)


def load(user_id: int) -> dict[str, Any]:
    with _lock(user_id):
        return _load_unlocked(int(user_id or 0))


def update(user_id: int, fn: Callable[[dict[str, Any]], Any]) -> Any:
    with _lock(user_id):
        st = _load_unlocked(int(user_id or 0))
        res = fn(st)
        _save_unlocked(int(user_id or 0), st)
        return res


def ensure_builder_dir(user_id: int) -> Path:
    """持久 docs-builder 为唯一权威目录；仅在缺 run_all.py 时从 builder_dir 一次性播种，不从 /tmp 反向覆盖。"""
    persistent = _state_dir(user_id) / "docs-builder"
    if (persistent / "run_all.py").is_file():
        return persistent
    src = Path(str(load(user_id)["config"].get("builder_dir") or ""))
    if (src / "run_all.py").is_file() and src.resolve() != persistent.resolve():
        persistent.mkdir(parents=True, exist_ok=True)
        for f in list(src.glob("*.py")) + [src / "logo.jpeg"]:
            if f.is_file():
                shutil.copyfile(f, persistent / f.name)
        if (src / "templates").is_dir():
            shutil.copytree(src / "templates", persistent / "templates", dirs_exist_ok=True)
    return persistent


def missing_cover_fields(user_id: int) -> list[str]:
    cov = load(user_id).get("cover") or {}
    return [COVER_LABELS[k] for k in CORE_COVER_KEYS if not str(cov.get(k) or "").strip()]


def apply_cover_updates(user_id: int, updates: dict[str, Any]) -> dict[str, str]:
    clean: dict[str, str] = {}
    bad_words = {"", "无", "空", "未知", "不详", "没有", "待定", "null", "none"}
    if isinstance(updates, dict):
        for k in COVER_LABELS:
            v = str(updates.get(k) or "").strip().strip("，。、；;：: \"'")
            if not v or v.lower() in bad_words or len(v) > 60:
                continue
            clean[k] = v
    if clean:
        def _apply(st: dict[str, Any]) -> None:
            for k, v in clean.items():
                st.setdefault("cover", {})[k] = v

        update(user_id, _apply)
    return clean


def extract_cover_regex(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not text:
        return out
    m = re.search(r"学号[是为：:\s]*(\d{6,20})", text)
    if m:
        out["student_id"] = m.group(1)
    m = re.search(r"(?:班级)[是为：:\s]*([0-9A-Za-z\u4e00-\u9fa5]{2,20}(?:班|级)?)", text)
    if m and m.group(1) not in ("班", "是", "为"):
        out["class_name"] = m.group(1).rstrip("的")
    m = re.search(r"姓名[是为：:\s]+([\u4e00-\u9fa5·]{2,5})(?:\s|[，。、；,]|$)", text)
    if m and m.group(1) not in ("什么", "怎么", "填啥", "多少"):
        out["name"] = m.group(1)
    return out


def _match_first(folder: Path, patterns: list[str]) -> Path | None:
    for pat in patterns:
        hits = sorted(
            [p for p in folder.glob(pat) if p.is_file() and not p.name.startswith("~$") and p.stat().st_size > 0],
            key=lambda p: ("待填" not in p.name, p.stat().st_mtime),
            reverse=True,
        )
        if hits:
            return hits[0]
    return None


def file_catalog(user_id: int) -> dict[str, dict[str, Any]]:
    st = load(user_id)
    root = Path(str(st["config"]["deliverables_dir"])).resolve()
    support = root / "支撑资料"
    zip_files = [
        p for p in root.glob("*.zip") if p.is_file() and p.stat().st_size > 0
    ]
    zip_files.sort(key=lambda p: ("待填" not in p.name, p.stat().st_mtime), reverse=True)
    found: dict[str, Path | None] = {
        "zip": zip_files[0] if zip_files else None,
        "report_docx": _match_first(root, ["实习报告*.docx", "*报告*.docx"]),
        "report_pdf": _match_first(root, ["实习报告*.pdf", "*报告*.pdf"]),
        "diary_docx": _match_first(root, ["*日志*.docx", "*实习记录*.docx"]),
        "diary_pdf": _match_first(root, ["*日志*.pdf", "*实习记录*.pdf"]),
        "grade_docx": _match_first(root, ["*成绩评定*.docx"]),
        "grade_pdf": _match_first(root, ["*成绩评定*.pdf"]),
        "calc_xlsx": _match_first(support, ["*计算底稿*.xlsx", "*.xlsx"]),
        "division_xlsx": _match_first(support, ["*分工*清单*.xlsx", "*分工*.xlsx"]),
    }
    catalog: dict[str, dict[str, Any]] = {}
    labels = {k: label for k, label, _ in FILE_SPECS}
    for key, p in found.items():
        if p is not None and p.exists():
            try:
                rp = p.resolve()
                if not rp.is_relative_to(root):
                    continue
                catalog[key] = {"path": str(rp), "label": labels.get(key, key), "size": p.stat().st_size}
            except OSError:
                continue
    return catalog


def resolve_file_keys(user_id: int, keys: list[str] | None) -> list[str]:
    catalog = file_catalog(user_id)
    requested = [str(k).strip() for k in (keys or []) if str(k or "").strip()]
    # 客户要 zip 而 zip 尚未打好时，降级为发出已生成的核心文件（只发真实存在的）
    expanded: list[str] = []
    for k in requested:
        if k == "zip" and "zip" not in catalog:
            for fallback in ("report_pdf", "report_docx", "diary_pdf", "grade_docx"):
                if fallback in catalog:
                    expanded.append(fallback)
            continue
        if k in catalog:
            expanded.append(k)
    out: list[str] = []
    seen: set[str] = set()
    for k in expanded[:8]:
        p = catalog[k]["path"]
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def allowed_targets(user_id: int) -> list[str]:
    cfg = load(user_id)["config"]
    targets: list[str] = []
    for t in (cfg.get("client_contact"), cfg.get("boss_contact")):
        t = str(t or "").strip()
        if t and t not in targets:
            targets.append(t)
    return targets


def role_for_contact(user_id: int, contact: str) -> str | None:
    cfg = load(user_id)["config"]
    c = str(contact or "").strip()
    if not c:
        return None
    if c == str(cfg.get("client_contact") or "").strip():
        return "client"
    bosses = {str(cfg.get("boss_contact") or "").strip(), *[str(x).strip() for x in (cfg.get("boss_aliases") or [])]}
    if c in bosses:
        return "boss"
    return None


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def clean_outbound_text(text: str) -> str:
    """剥掉模型偶发输出的 <tool_call>/<function>/<parameter> 机器标签块，只保留人读文本。"""
    s = str(text or "")
    s = re.sub(r"<tool_call\b[^>]*>[\s\S]*?(?:</tool_call>|$)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<tool_call\b[\s\S]*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"</?(?:function|parameter)\b[^>]*>", "", s, flags=re.IGNORECASE)
    return s.strip()


def is_safe_outbound_text(text: str) -> bool:
    """判断文本是否适合发给真人微信（不含工具调用标签、本机路径、原始 JSON 代码块）。"""
    t = str(text or "").strip()
    if not t:
        return False
    low = t.lower()
    if any(bad in low for bad in ("<tool_call", "</tool_call", "<function", "</function", "<parameter", "/users/", "file_path=")):
        return False
    if t.startswith(("{", "```", "[{")):
        return False
    return True


_SAFE_MONEY_NEGATIONS = (
    "尚未到账", "未到账", "还没到账", "没到账", "未收款", "待收款", "未确认收款", "是否到账", "有没有到账", "核实到账", "确认到账后",
    "尚未转出", "未转出", "未退款", "还没退", "没有退", "未转给你", "还没转", "没转", "不能退", "无法退款",
)
_RECEIPT_CLAIM_RE = re.compile(r"已到账|已收款|已确认收款|钱已收到|款已收到|收到(?:你|您|客户)?的?(?:钱|货款|转账|红包)|转账已收到|红包已收到|已付清")
_PAY_CLAIM_RE = re.compile(r"已转给你|已经转给你|转给你了|钱已转出|已转出|已退款给你|已退给你|退给你了|已经退了|退款已到账|红包已发出")


def _extract_amount(text: str) -> str:
    m = re.search(r"[¥￥]\s*(\d+(?:\.\d{1,2})?)", text)
    if not m:
        m = re.search(r"(?<![\d.])(\d{1,6}\.\d{1,2})(?![\dMm])", text)
    if m:
        return f"¥{m.group(1)}"
    m = re.search(r"(?<![\d.])(\d{1,5}(?:\.\d{1,2})?)\s*(?:元|块)", text)
    return f"¥{m.group(1)}" if m else ""


def claims_unverified_receipt(text: str) -> bool:
    """文本是否断言「已到账/已收款」（排除否定提醒语境）。"""
    s = str(text or "")
    for neg in _SAFE_MONEY_NEGATIONS:
        s = s.replace(neg, "")
    return bool(_RECEIPT_CLAIM_RE.search(s) or _PAY_CLAIM_RE.search(s))


def parse_money_event(message: str, role: str = "") -> dict[str, Any] | None:
    """确定性识别转账/红包卡片与收付资金事件：区分收钱（对方付给我方）与发钱（我方付给对方）。"""
    msg = str(message or "")
    if not msg.strip():
        return None
    is_card = "转账/红包卡片" in msg or "微信转账" in msg or "微信红包" in msg or "恭喜发财" in msg
    if is_card:
        direction = "pay" if ("我方发出转账/红包" in msg or "我：微信转账" in msg) else "receive"
    elif (
        (role == "boss" and re.search(r"(?:转|退|打|付).{0,8}(?:给|至)(?:客户|变树|对方|他|她)|(?:给|至)(?:客户|变树|对方).{0,4}(?:转|退|打|付)", msg))
        or (role != "boss" and re.search(r"(?:退款|退钱|退给我|返现|把钱退)", msg))
    ):
        direction = "pay_request"
    elif role != "boss" and re.search(r"(?:转账|转了|转给|已转|付款|付给|付了|打款|红包)", msg) and re.search(r"(?:给你|给您|转你|付你|已转|转过去|转你了|付好了)", msg):
        direction = "receive_claim"
    else:
        return None

    body = re.sub(r"\[[^\]]*卡片[^\]]*\]", "", msg)
    amount = _extract_amount(msg)
    if re.search(r"已退还|已退回|已退款", msg):
        state = "refunded"
    elif re.search(r"已收款|已到账|已领取|已确认收款", msg):
        state = "received"
    elif re.search(r"待收款|待领取|转账给你|未收款|未领取|点击收款", msg):
        state = "pending"
    else:
        state = "unknown"
    kind = "redpacket" if ("红包" in body or "恭喜发财" in body) else "transfer"
    return {"kind": kind, "is_card": is_card, "direction": direction, "amount": amount, "state": state}


def money_state_label(direction: str, state: str) -> str:
    if direction == "receive":
        return {
            "received": "已收款（我方已收到这笔款项）",
            "pending": "待收款（对方已发起，但我方尚未收款进账）",
            "refunded": "已退还",
            "unknown": "未读到明确已收款状态（不得视为已到账）",
        }.get(state, "状态未识别")
    return {
        "received": "对方已收款（我方发出去的钱已被对方收下）",
        "pending": "对方待收款（我方已发出，对方尚未领取）",
        "refunded": "已退还我方",
        "unknown": "未读到对方收款状态",
    }.get(state, "状态未识别")


def money_prompt_block(me: dict[str, Any], contact: str) -> str:
    kind_cn = "红包" if me.get("kind") == "redpacket" else "微信转账"
    dir_map = {
        "receive": f"收钱方向：{contact} 付款给我方（钱流入我方），不是我方发钱",
        "pay": f"发钱方向：我方付款给 {contact}（钱从我方支出），绝不能当成对方给我们付钱",
        "receive_claim": f"对方口头声称已转/已付款给 {contact} 我方，但本条不是屏幕转账卡片，尚无卡片与到账凭证",
        "pay_request": "发钱/退款请求：对方要求我方向其转钱或退款（资金从我方流出）",
    }
    amt_rule = f"金额只准使用识别到的 {me['amount']}" if me.get("amount") else "未识别到具体金额，严禁在回复、汇报、记忆中编造任何金额数字"
    state_rule = (
        "卡片明确显示已收款：只有 direction=receive（收钱方向）时才可表示客户这笔钱我方已收到；direction=pay（发钱方向）只能表示对方收了我方的钱。"
        if me.get("state") == "received"
        else "当前未确认已到账！reply、boss_report、send_client、remember 严禁出现「已到账/已收款/钱已收到」等表述。"
    )
    return (
        "【资金事件客观识别（系统从屏幕OCR解析，优先级最高，严禁违背）】\n"
        f"- 类型：{kind_cn}；真实方向：{dir_map.get(me.get('direction'), me.get('direction'))}\n"
        f"- 金额：{me.get('amount') or '未识别'}（{amt_rule}）\n"
        f"- 卡片状态：{money_state_label(str(me.get('direction')), str(me.get('state')))}。{state_rule}\n"
        "- 发钱约束：我/业务方没有任何自动微信转账或付款能力。涉及给客户转账、退款、发红包（发钱）时，只能如实说明需老板本人操作或授权，绝不可声称钱已经转出/退掉。\n"
        "- 收钱约束：若对方转账处于待收款或未识别状态，回复客户确认看到转账即可（如说明老板确认后处理），向老板汇报真实金额与待收款状态请老板核对/收款；绝不可把「看到转账卡片」说成「已收款到账」。\n"
    )


def _safe_money_reply(me: dict[str, Any]) -> str:
    amt = f"（{me['amount']}）" if me.get("amount") else ""
    d, s = me.get("direction"), me.get("state")
    if d == "receive":
        if s == "received":
            return f"转账{amt}已确认收到，谢谢！"
        if s == "pending":
            return f"转账信息看到了{amt}，不过这边卡片还显示待收款、尚未到账，等确认收款后跟你说。"
        if s == "refunded":
            return "看到这笔转账显示已退还，具体原因我们再核对一下。"
        return f"转账卡片我看到了{amt}，不过卡片上的收款状态没显示全，等老板核对确认后我跟你说一声。"
    if d == "pay":
        return f"这是我方发出的款项{amt}，收付状态以微信卡片实际显示为准。"
    if d == "receive_claim":
        return "你说的转账我这边先在聊天里核实一下转账卡片和到账状态，确认后再回复你，先不乱报金额哈。"
    return "发钱/退款需要老板本人确认并操作，我先记录下来向老板核对，不会直接谎称已经转过去了。"


def guard_money_decision(
    data: dict[str, Any], me: dict[str, Any] | None, contact: str, role: str, message: str
) -> tuple[dict[str, Any], str]:
    """对模型资金相关输出做强护栏：拦截虚假到账断言与编造金额，返回 (清洗后data, 需优先发老板的资金汇报或空串)。"""
    if not me:
        return data, ""
    d, s, amt = str(me.get("direction")), str(me.get("state")), str(me.get("amount") or "")
    receive_confirmed = d == "receive" and s == "received" and bool(me.get("is_card"))
    safe_reply = _safe_money_reply(me)

    def _bad_amt(t: str) -> bool:
        if not amt:
            # 本次卡片/消息未识别到金额，但模型写了具体「X元」或「¥X」金额 -> 属于脑补
            return bool(re.search(r"[¥￥]\s*\d|(?<![\d.])\d+(?:\.\d+)?\s*(?:元|块)", t))
        nums = re.findall(r"[¥￥]\s*(\d+(?:\.\d{1,2})?)|(?<![\d.])(\d{1,5}(?:\.\d{1,2})?)\s*(?:元|块)", t)
        target = amt.lstrip("¥")
        for a, b in nums:
            val = a or b
            if val and float(val) != float(target):
                return True
        return False

    def _untrusted(t: str) -> bool:
        s_t = str(t or "")
        if not receive_confirmed and claims_unverified_receipt(s_t):
            return True
        if d in ("pay", "pay_request") and claims_unverified_receipt(s_t):
            return True
        return _bad_amt(s_t)

    out = dict(data)
    if _untrusted(str(out.get("reply") or "")):
        out["reply"] = safe_reply
    if isinstance(out.get("send_client"), dict) and _untrusted(str(out["send_client"].get("text") or "")):
        sc = dict(out["send_client"])
        sc["text"] = safe_reply
        out["send_client"] = sc

    mems = out.get("remember") if isinstance(out.get("remember"), list) else []
    mems = [str(m) for m in mems if str(m).strip() and not _untrusted(str(m))][:3]
    if me.get("is_card"):
        dir_cn = "向我方付款（收钱方向，资金流入我方）" if d == "receive" else "收到我方付款（发钱方向，资金流出我方，非客户付款）"
        fact = (
            f"资金OCR记录（{time.strftime('%m-%d %H:%M')}）：{contact}{dir_cn}，"
            f"金额={amt or '未识别'}，{money_state_label(d, s)}。"
        )
        mems = [fact] + [m for m in mems if m != fact][:2]
    out["remember"] = mems

    forced_report = ""
    state_cn = money_state_label(d, s)
    if d == "receive" and me.get("is_card"):
        tail = "" if s == "received" else "目前尚未确认到账，需要老板在微信里核对并点击收款。"
        standard = f"客户{contact}发来{'红包' if me.get('kind') == 'redpacket' else '转账'}卡片，方向：对方付给我方（收钱），金额：{amt or '未识别到'}，卡片状态：{state_cn}。{tail}"
        br = str(out.get("boss_report") or "").strip()
        if _untrusted(br) or not br:
            out["boss_report"] = standard
        # 资金事件不受普通汇报10分钟节流吞掉，由 brain 用资金专用指纹去重后直发老板
        forced_report = standard
    elif d == "receive_claim":
        out["boss_report"] = f"客户{contact}口头称已转/已付款{('（提及金额 ' + amt + '）') if amt else ''}，但本条不是转账卡片，屏幕尚未核实到对应转账卡片与到账状态，请勿按已收款记账。"
    elif d == "pay_request" and role != "boss":
        out["boss_report"] = f"客户{contact}提出退款/发钱相关诉求{('（涉及金额 ' + amt + '）') if amt else ''}，这属于我方出钱（发钱），需老板拍板并本人操作，AI未向对方承诺已转账或已退款。"
    return out, forced_report


def enqueue_outbox(
    user_id: int, target: str, text: str = "", files: list[str] | None = None,
    source: str = "manual", kind: str = "chat", visibility: str = "",
) -> dict[str, Any]:
    uid = int(user_id or 0)
    target = str(target or "").strip()
    kind = "moment" if kind == "moment" else "chat"
    vis = str(visibility or "public") if kind == "moment" else ""
    if kind == "moment" and vis not in ("private", "public"):
        return {"ok": False, "error": "visibility 仅支持 private（仅自己可见）或 public（公开）"}
    text = clean_outbound_text(str(text or ""))
    if text and not is_safe_outbound_text(text):
        return {"ok": False, "rejected": True, "error": "外发文本含工具标签/本机路径/原始JSON，已安全拦截不发送"}
    paths: list[str] = []
    for f in files or []:
        fp = Path(str(f)).expanduser()
        if fp.is_file() and fp.stat().st_size > 0 and fp.stat().st_size < 100 * 1024 * 1024:
            paths.append(str(fp.resolve()))
    if not text and not paths:
        return {"ok": False, "error": "空消息且无附件，未入队"}

    def _do(st: dict[str, Any]) -> dict[str, Any]:
        cfg = st["config"]
        legal = {str(cfg.get("client_contact") or "").strip(), str(cfg.get("boss_contact") or "").strip()} - {""}
        if kind != "moment" and target not in legal:
            return {"ok": False, "error": f"目标「{target}」不在允许外发联系人内（仅 {sorted(legal)}）"}
        now = time.time()
        outbox = st.get("outbox") or []
        nt = _norm_text(text)
        for it in outbox:
            if it.get("target") != target:
                continue
            if it.get("status") in ("pending", "sending") and _norm_text(it.get("text")) == nt and (it.get("files") or []) == paths:
                return {"ok": True, "id": it["id"], "deduped": True}
            if it.get("status") == "sent" and now - float(it.get("done_at") or 0) < 900 and nt and _norm_text(it.get("text")) == nt and (it.get("files") or []) == paths:
                return {"ok": True, "id": it["id"], "deduped": True}
        item = {
            "id": uuid.uuid4().hex[:16],
            "kind": kind,
            "visibility": vis,
            "target": target,
            "text": text,
            "files": paths,
            "source": source,
            "status": "pending",
            "attempts": 0,
            "created_at": now,
            "updated_at": now,
            "done_at": 0.0,
            "error": "",
            "detail": "",
        }
        outbox.append(item)
        st["outbox"] = outbox[-300:]
        return {"ok": True, "id": item["id"], "deduped": False}

    return update(uid, _do)


def enqueue_moment(
    user_id: int, text: str = "", files: list[str] | None = None,
    visibility: str = "public", file_keys: list[str] | None = None,
) -> dict[str, Any]:
    """入队一条朋友圈任务；图片仅收图片格式，模型侧仅通过 file_keys 引用已核实交付文件。"""
    paths: list[str] = []
    for p in resolve_file_keys(int(user_id or 0), file_keys):
        if Path(p).suffix.lower() in MOMENT_IMAGE_EXTS and Path(p).is_file():
            paths.append(str(Path(p).resolve()))
    for f in files or []:
        fp = Path(str(f)).expanduser()
        if fp.suffix.lower() in MOMENT_IMAGE_EXTS and fp.is_file() and fp.stat().st_size > 0:
            paths.append(str(fp.resolve()))
    return enqueue_outbox(
        user_id, MOMENT_TARGET, text, list(dict.fromkeys(paths))[:9],
        source="moment", kind="moment", visibility=str(visibility or "public").strip().lower(),
    )


def moment_status(user_id: int, item_id: str = "") -> dict[str, Any]:
    items = [it for it in (load(user_id).get("outbox") or []) if it.get("kind") == "moment"]
    if item_id:
        items = [it for it in items if it.get("id") == item_id]
    slim = [
        {k: it.get(k) for k in ("id", "text", "visibility", "status", "detail", "error", "created_at", "done_at")}
        for it in items[-10:][::-1]
    ]
    return {"ok": True, "items": slim}


def claim_outbox(user_id: int) -> dict[str, Any] | None:
    uid = int(user_id or 0)

    def _do(st: dict[str, Any]) -> dict[str, Any] | None:
        now = time.time()
        todo = [it for it in st.get("outbox") or [] if it.get("status") == "pending" and float(it.get("next_try") or 0) <= now]
        if todo:
            it = sorted(todo, key=lambda x: float(x.get("created_at") or 0))[0]
            it["status"] = "sending"
            it["attempts"] = int(it.get("attempts") or 0) + 1
            it["updated_at"] = now
            return copy.deepcopy(it)
        return None

    return update(uid, _do)


def ack_outbox(user_id: int, item_id: str, ok: bool, detail: str = "", error: str = "") -> dict[str, Any]:
    uid = int(user_id or 0)

    def _do(st: dict[str, Any]) -> dict[str, Any]:
        for it in st.get("outbox") or []:
            if it.get("id") == item_id:
                if it.get("status") not in ("sending", "pending"):
                    return {"ok": True, "already": True, "status": it.get("status")}
                now = time.time()
                it["status"] = "sent" if ok else "failed"
                it["done_at"] = now
                it["updated_at"] = now
                it["detail"] = str(detail or "")[:500]
                it["error"] = str(error or "")[:500]
                st.setdefault("receipts", []).append({
                    "ts": now,
                    "target": it.get("target"),
                    "text": (it.get("text") or "")[:200],
                    "files": [Path(f).name for f in (it.get("files") or [])],
                    "ok": bool(ok),
                    "detail": it["detail"],
                    "error": it["error"],
                    "id": item_id,
                })
                st["receipts"] = st["receipts"][-200:]
                if ok and it.get("kind") != "moment":
                    append_hist = st.setdefault("history", {}).setdefault(str(it.get("target")), [])
                    entry: dict[str, Any] = {"who": "我", "text": it.get("text") or "", "ts": now}
                    fnames = [Path(f).name for f in (it.get("files") or [])]
                    if fnames:
                        entry["files"] = fnames
                    if entry["text"] or fnames:
                        append_hist.append(entry)
                        st["history"][str(it.get("target"))] = append_hist[-80:]
                return {"ok": True, "status": it["status"]}
        return {"ok": False, "error": "outbox id not found"}

    return update(uid, _do)


def retry_failed(user_id: int, item_ids: list[str] | None = None) -> dict[str, Any]:
    uid = int(user_id or 0)
    wanted = set(item_ids) if item_ids else None

    def _do(st: dict[str, Any]) -> list[str]:
        now = time.time()
        ids: list[str] = []
        for it in st.get("outbox") or []:
            stale_send = it.get("status") == "sending" and now - float(it.get("updated_at") or 0) > 180
            if it.get("status") == "failed" or stale_send:
                if wanted is not None and it["id"] not in wanted:
                    continue
                it.update(status="pending", attempts=0, done_at=0.0, updated_at=now, next_try=0.0)
                ids.append(it["id"])
                if len(ids) >= 5:
                    break
        return ids

    ids = update(uid, _do)
    return {"ok": True, "queued_ids": ids, "requeued_existing": bool(ids)}


def is_new_incoming(user_id: int, contact: str, text: str) -> bool:
    """只读判断是否在 15 分钟去重窗口内已受理（不写状态，模型失败可重试）。"""
    text = str(text or "").strip()
    if not text:
        return False
    h = hashlib.sha1(f"{contact}|{_norm_text(text)}".encode()).hexdigest()
    with _lock(int(user_id or 0)):
        seen = (load(user_id).get("inbound_seen") or {}).get(h)
    return not seen or (time.time() - float(seen) >= 900)


def record_incoming(user_id: int, contact: str, text: str) -> bool:
    """记录一条客户/老板新消息到员工记忆；15分钟内同文去重，返回是否为新消息。"""
    text = str(text or "").strip()
    if not text:
        return False
    uid = int(user_id or 0)
    h = hashlib.sha1(f"{contact}|{_norm_text(text)}".encode()).hexdigest()

    def _do(st: dict[str, Any]) -> bool:
        now = time.time()
        seen = st.setdefault("inbound_seen", {})
        prev = float(seen.get(h) or 0)
        seen[h] = now
        if len(seen) > 500:
            for k in sorted(seen, key=lambda x: seen[x])[:100]:
                seen.pop(k, None)
        if now - prev < 900:
            return False
        lst = st.setdefault("history", {}).setdefault(str(contact), [])
        lst.append({"who": "对方", "text": text[:1200], "ts": now})
        st["history"][str(contact)] = lst[-80:]
        return True

    return update(uid, _do)


def record_note(user_id: int, contact: str, text: str) -> None:
    def _do(st: dict[str, Any]) -> None:
        lst = st.setdefault("history", {}).setdefault(str(contact), [])
        lst.append({"who": "系统备注", "text": str(text)[:400], "ts": time.time()})
        st["history"][str(contact)] = lst[-80:]

    update(user_id, _do)


def add_facts(user_id: int, facts: list[str]) -> None:
    clean = [str(f).strip() for f in (facts or []) if str(f or "").strip()][:10]
    if not clean:
        return

    def _do(st: dict[str, Any]) -> None:
        cur = st.setdefault("facts", [])
        for f in clean:
            if f not in cur:
                cur.append(f)
        st["facts"] = cur[-60:]

    update(user_id, _do)


def recent_sent_files(user_id: int, target: str, within_sec: float = 3600) -> list[str]:
    st = load(user_id)
    now = time.time()
    names: list[str] = []
    for r in st.get("receipts", []):
        if r.get("target") == target and r.get("ok") and now - float(r.get("ts") or 0) <= within_sec:
            names.extend(r.get("files") or [])
    return names


def mark_notified(user_id: int, key: str, value: Any = True) -> None:
    def _do(st: dict[str, Any]) -> None:
        st.setdefault("notified", {})[key] = {"value": value, "ts": time.time()}

    update(user_id, _do)


def get_notified(user_id: int, key: str, max_age_sec: float = 0) -> Any:
    ent = (load(user_id).get("notified") or {}).get(key)
    if not isinstance(ent, dict):
        return None
    if max_age_sec > 0 and time.time() - float(ent.get("ts") or 0) > max_age_sec:
        return None
    return ent.get("value")


def status_snapshot(user_id: int) -> dict[str, Any]:
    uid = int(user_id or 0)
    st = load(uid)
    cat = file_catalog(uid)
    now = time.time()
    outbox = st.get("outbox", [])
    counts = {
        s: sum(1 for it in outbox if it.get("status") == s)
        for s in ("pending", "sending", "sent", "failed")
    }
    recent_ob = [
        {
            "id": it["id"],
            "target": it["target"],
            "text": (it.get("text") or "")[:160],
            "files": [Path(f).name for f in (it.get("files") or [])],
            "status": it.get("status"),
            "source": it.get("source"),
            "created_at": it.get("created_at"),
            "done_at": it.get("done_at"),
            "error": it.get("error") or "",
            "detail": it.get("detail") or "",
        }
        for it in outbox[-15:]
    ][::-1]
    recent_receipts = list(st.get("receipts", []))[-12:][::-1]
    last_ob_ts = max([float(it.get("created_at") or 0) for it in outbox] or [0])
    return {
        "ok": True,
        "employee_id": "campus-sales-employee",
        "employee_name": "校园业务员",
        "user_id": uid,
        "config": st["config"],
        "cover": st["cover"],
        "missing_cover": missing_cover_fields(uid),
        "topic": st["config"].get("topic_title"),
        "deliverables_dir": st["config"]["deliverables_dir"],
        "deliverables": {
            "generated_at": st["deliverables"].get("generated_at"),
            "running": st["deliverables"].get("running"),
            "last_error": st["deliverables"].get("last_error"),
            "files": [
                {"key": k, "label": v["label"], "path": v["path"], "size": v["size"]}
                for k, v in cat.items()
            ],
        },
        "outbox_counts": counts,
        "recent_outbox": recent_ob,
        "recent_receipts": recent_receipts,
        "last_outbox_at": last_ob_ts,
        "facts": st.get("facts", [])[-15:],
        "recent_history": {
            c: [
                {"who": h.get("who"), "text": (h.get("text") or "")[:120], "files": h.get("files") or [], "ts": h.get("ts")}
                for h in st.get("history", {}).get(c, [])[-8:]
            ]
            for c in (st["config"]["client_contact"], st["config"]["boss_contact"])
        },
        "ts": now,
    }
