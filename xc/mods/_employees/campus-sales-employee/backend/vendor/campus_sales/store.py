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
    """把文档生成脚本与校徽持久化到 profile 下并在每次构建前同步最新版本，避免 /tmp 清理或旧缓存。"""
    st = load(user_id)
    persistent = _state_dir(user_id) / "docs-builder"
    src_dir = Path(str(st["config"].get("builder_dir") or "/tmp/xc-campus-docs-build"))
    if (src_dir / "run_all.py").is_file() and src_dir.resolve() != persistent.resolve():
        persistent.mkdir(parents=True, exist_ok=True)
        for f in list(src_dir.glob("*.py")) + [src_dir / "logo.jpeg"]:
            if f.is_file():
                shutil.copyfile(f, persistent / f.name)
        return persistent
    return src_dir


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
        for it in st.get("outbox") or []:
            if it.get("status") == "pending":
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
    st = load(user_id)
    failed = [it for it in st.get("outbox", []) if it.get("status") in ("failed",) or (it.get("status") == "sending" and time.time() - float(it.get("updated_at") or 0) > 180)]
    if item_ids:
        failed = [it for it in failed if it["id"] in set(item_ids)]
    created = []
    for it in failed[:5]:
        r = enqueue_outbox(
            user_id, it["target"], it.get("text") or "", it.get("files") or [],
            source="explicit_retry", kind=it.get("kind", "chat"), visibility=it.get("visibility", ""),
        )
        if r.get("ok"):
            created.append(r["id"])
    return {"ok": True, "queued_ids": created}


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
