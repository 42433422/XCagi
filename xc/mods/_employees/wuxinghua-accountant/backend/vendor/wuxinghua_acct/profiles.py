"""客户抬头别名、联系人/负责人继承、原版连续订单编号与规格众数解析。"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from . import ingest, store

# alias -> (workbook stem hint, canonical ledger col-A tag, buyer display name or None)
BUILTIN_ALIASES: dict[str, tuple[str, str, str | None]] = {
    "金汉武家私": ("侯雪梅", "金汉武", "金汉武家私"),
    "金武汉家私": ("侯雪梅", "金汉武", "金汉武家私"),
    "金武汉": ("侯雪梅", "金汉武", "金汉武家私"),
    "金汉武": ("侯雪梅", "金汉武", "金汉武家私"),
    "迎扬电视墙家私": ("迎扬李总", "迎扬", "迎扬电视墙家私"),
    "迎扬电视墙": ("迎扬李总", "迎扬", "迎扬电视墙家私"),
    "迎扬李总": ("迎扬李总", "迎扬", "迎扬电视墙家私"),
    "迎扬": ("迎扬李总", "迎扬", "迎扬电视墙家私"),
}

_SEQ_CACHE: dict[str, dict[str, Any]] = {}


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).replace("（", "(").replace("）", ")")


def model_match_key(model: Any) -> str:
    return ingest.clean_model(model).replace("：", ":").upper()


def _custom_aliases(user_id: int) -> dict[str, list[str]]:
    return store.get_kv(user_id, "unit_alias_map", {}) or {}


def workbook_hint(user_id: int, unit_query: str) -> str:
    q = re.sub(r"\s+", "", str(unit_query or ""))
    custom = _custom_aliases(user_id)
    for alias, stem in custom.items():
        if q == alias or _norm(q) == _norm(alias):
            return str(stem)
    if q in BUILTIN_ALIASES:
        return BUILTIN_ALIASES[q][0]
    for alias, (stem, _, _) in sorted(BUILTIN_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if q in alias:
            return stem
    return q


def alias_meta(user_id: int, unit_query: str) -> dict[str, str]:
    q = re.sub(r"\s+", "", str(unit_query or ""))
    custom = _custom_aliases(user_id)
    for alias, stem in custom.items():
        if q == alias or (q in alias and len(q) >= 2):
            return {"stem": str(stem), "ledger_tag": alias, "buyer": alias if alias.endswith("家私") else f"{alias}家私"}
    if q in BUILTIN_ALIASES:
        st, tag, buyer = BUILTIN_ALIASES[q]
        return {"stem": st, "ledger_tag": tag, "buyer": buyer or ""}
    for alias, (st, tag, buyer) in sorted(BUILTIN_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if alias in q:
            return {"stem": st, "ledger_tag": tag, "buyer": buyer or ""}
    return {"stem": q, "ledger_tag": "", "buyer": ""}


def match_alias_in_text(user_id: int, text: str) -> dict[str, Any] | None:
    best = None
    candidates: dict[str, tuple[str, str, str]] = dict(BUILTIN_ALIASES)
    for alias, stem in _custom_aliases(user_id).items():
        candidates[str(alias)] = (str(stem), str(alias), str(alias))
    for alias, (stem, tag, buyer) in candidates.items():
        pos = text.find(alias)
        if pos < 0:
            continue
        key = (-pos, len(alias))
        if best is None or key > best[0]:
            best = (key, {"query": alias, "stem": stem, "ledger_tag": tag, "buyer": buyer or ""})
    return best[1] if best else None


def find_in_date(user_id: int, msg: str) -> str:
    m = re.search(r"(20\d{2})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})\s*日?", msg)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return ""
    m = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日", msg)
    if m:
        y = 2026
        ym = re.search(r"(20\d{2})\s*年", msg)
        if ym:
            y = int(ym.group(1))
        try:
            return dt.date(y, int(m.group(1)), int(m.group(2))).isoformat()
        except ValueError:
            return ""
    return ""


def format_order_no(yy: int, month: int, seq: int) -> str:
    return f"{int(yy) % 100:02d}-{int(month):03d}{int(seq):05d}A"


def parse_order_seq(order_no: str, yy: int | None = None, month: int | None = None) -> int | None:
    s = str(order_no or "")
    for pat in (r"\s*(\d{2})-(0\d{2})(\d{4,5})A?\s*", r"\s*(\d{2})-(\d{2})(\d{4,5})A?\s*"):
        m = re.fullmatch(pat, s, re.I)
        if not m:
            continue
        yy_v, mm_v, seq_v = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if not (1 <= mm_v <= 12):
            continue
        if yy is not None and yy_v != int(yy) % 100:
            return None
        if month is not None and mm_v != int(month):
            return None
        return seq_v
    return None


def _source_seqs(source_dir: str, yy: int, month: int) -> set[int]:
    base = Path(source_dir) if source_dir else Path("__none__")
    sd = base / "26年出货单打印" if (base / "26年出货单打印").is_dir() else base
    stamp = ""
    try:
        stamp = f"{sd.stat().st_mtime_ns}:{len(list(sd.glob('*.xlsx')))}" if sd.is_dir() else "none"
    except OSError:
        stamp = "err"
    ck = f"{sd}|{yy}|{month}|{stamp}"
    if ck in _SEQ_CACHE:
        return _SEQ_CACHE[ck]["seqs"]
    seqs: set[int] = set()
    if sd.is_dir():
        for p in sorted(sd.glob("*.xlsx")):
            if p.name.startswith("~$") or p.name.startswith("."):
                continue
            try:
                wb = load_workbook(p, read_only=True, data_only=True)
                for sn in wb.sheetnames[:2]:
                    ws = wb[sn]
                    for row in ws.iter_rows(min_row=1, max_row=3, max_col=3, values_only=True):
                        for v in row:
                            if isinstance(v, str) and "订单编号" in v:
                                m = re.search(r"订单编号\s*[:：]\s*(\S+)", v)
                                if m:
                                    s = parse_order_seq(m.group(1), yy, month)
                                    if s is not None:
                                        seqs.add(s)
                wb.close()
            except Exception:
                continue
    _SEQ_CACHE.clear()
    _SEQ_CACHE[ck] = {"seqs": seqs}
    return seqs


def alloc_order_no(user_id: int, source_dir: str, order_date: str, explicit: str | None = None) -> str:
    try:
        d_obj = dt.date.fromisoformat(order_date[:10])
    except ValueError:
        d_obj = dt.date.today()
    yy, month = d_obj.year, d_obj.month
    ym = f"{yy:04d}-{month:02d}"
    used_nos: set[str] = set()
    with store.closing_connect(user_id) as conn:
        for r in conn.execute("SELECT order_no, status FROM orders").fetchall():
            used_nos.add(str(r["order_no"]))
    src_seqs = _source_seqs(source_dir, yy, month)

    if explicit:
        ex = explicit.strip()
        st = store.get_kv(user_id, "order_seq_state", {}) or {}
        es = parse_order_seq(ex, yy, month)
        last = int(st.get("last_seq") or 0) if st.get("ym") == ym else 0
        store.set_kv(user_id, "order_seq_state", {"ym": ym, "last_seq": max(last, es or 0)})
        return ex

    st = store.get_kv(user_id, "order_seq_state", {}) or {}
    if st.get("ym") == ym and st.get("last_seq") is not None:
        seq = int(st["last_seq"]) + 1
    else:
        db_seqs = [parse_order_seq(no, yy, month) for no in used_nos]
        mx = max(list(src_seqs) + [s for s in db_seqs if s is not None] + [0])
        seq = mx + 1 if mx else 1

    cand = format_order_no(yy, month, seq)
    while cand in used_nos or (parse_order_seq(cand, yy, month) in src_seqs and st.get("ym") != ym):
        seq += 1
        cand = format_order_no(yy, month, seq)
    store.set_kv(user_id, "order_seq_state", {"ym": ym, "last_seq": seq})
    return cand


def set_order_seq_start(user_id: int, start_seq: int, order_date: str | None = None) -> dict[str, Any]:
    d_obj = dt.date.fromisoformat(order_date) if order_date else dt.date.today()
    ym = f"{d_obj.year:04d}-{d_obj.month:02d}"
    store.set_kv(user_id, "order_seq_state", {"ym": ym, "last_seq": int(start_seq) - 1})
    nxt = format_order_no(d_obj.year, d_obj.month, int(start_seq))
    return {"ym": ym, "next_order_no": nxt}


def spec_info(user_id: int, unit: str, model: str) -> tuple[float | None, str]:
    m_key = model_match_key(model)
    paren_base = m_key.split("(", 1)[0] if "(" in m_key else m_key
    conn = store.connect(user_id)
    try:
        rows = conn.execute(
            "SELECT model, spec, biz_date FROM shipment_items WHERE unit=? AND is_return=0 AND spec IS NOT NULL AND ABS(spec)>0",
            (unit,),
        ).fetchall()
    finally:
        conn.close()

    exact: dict[float, list[str]] = {}
    broad: dict[float, list[str]] = {}
    for r in rows:
        rm = model_match_key(r["model"])
        sp = float(r["spec"])
        bd = str(r["biz_date"] or "")
        if rm == m_key:
            exact.setdefault(sp, []).append(bd)
        if rm == paren_base or rm.startswith(paren_base + "("):
            broad.setdefault(sp, []).append(bd)

    def pick(dic: dict[float, list[str]]) -> tuple[float | None, int]:
        if not dic:
            return None, 0
        ranked = sorted(dic.items(), key=lambda kv: (len(kv[1]), max(kv[1] or [""])), reverse=True)
        return ranked[0][0], len(ranked[0][1])

    if exact:
        sp, n = pick(exact)
        return sp, f"同型号历史众数规格（{n}笔）"
    if broad:
        sp, n = pick(broad)
        return sp, f"同系列型号历史众数规格（{n}笔）"
    return None, ""


def resolve_contact(user_id: int, stem: str, explicit_contact: str | None, template_contact: str) -> str:
    if explicit_contact:
        return str(explicit_contact).strip()
    ov = store.get_kv(user_id, f"contact_override:{stem}", "") or ""
    if ov:
        return str(ov)
    return template_contact
