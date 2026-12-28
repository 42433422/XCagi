"""多客户 Excel/Word 解析与产品库入库（AI-first 语义兼容 + 确定性勾稽护栏）。"""

from __future__ import annotations

import datetime as dt
import re
import warnings
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel

from . import store

warnings.filterwarnings("ignore")

_MONEY_RE = re.compile(r"^[\s￥¥]*[-+]?[\d,，]+(?:\.\d+)?[\s元]*$")


def num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip()
        if not s or not _MONEY_RE.match(s):
            return None
        try:
            return float(s.replace("￥", "").replace("¥", "").replace(",", "").replace("，", "").replace("元", "").strip())
        except ValueError:
            return None
    return None


def clean_model(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    s = str(v).split("\n")[0].strip()
    s = s.replace("（", "(").replace("）", ")").replace("＃", "#")
    return re.sub(r"\s+", "", s).upper()


def primary_model(m: str) -> str:
    m = clean_model(m)
    if "(" in m:
        head = m.split("(", 1)[0]
        if head:
            return head
    return m


def parse_date(v: Any, default_year: int | None = None) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    n = num(v)
    if n is not None and 30000 < n < 60000 and abs(n - round(n)) < 1e-6:
        try:
            return from_excel(n).date()
        except Exception:
            return None
    if isinstance(v, str):
        s = v.strip()
        m = re.search(r"(20\d{2})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})", s)
        if m:
            try:
                return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return None
        m = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日?", s)
        if m and default_year:
            try:
                return dt.date(default_year, int(m.group(1)), int(m.group(2)))
            except ValueError:
                return None
    return None


def sheet_year_hint(sheet: str, default: int = 2026) -> int:
    m = re.search(r"(20\d{2})", sheet)
    if m:
        return int(m.group(1))
    m = re.search(r"(?<!\d)(\d{2})年", sheet)
    if m:
        return 2000 + int(m.group(1))
    if sheet.startswith("26"):
        return 2026
    if sheet.startswith("25"):
        return 2025
    return default


def read_rows(wb, sheet: str, max_row: int = 2000, max_col: int = 28) -> list[list[Any]]:
    ws = wb[sheet]
    out = []
    for r in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 0, max_row), max_col=min(ws.max_column or max_col, max_col), values_only=True):
        row = list(r)
        if len(row) < max_col:
            row += [None] * (max_col - len(row))
        out.append(row)
        if len(out) >= max_row:
            break
    return out


def find_chain_columns(rows: list[list[Any]]) -> dict[str, Any]:
    """定位五列链：数量/件(q) × 规格(s) = 数量KG(k)，KG(k) × 单价(p) = 金额(a)。"""
    w = 26
    norm_rows = [(r + [None] * w)[:w] for r in rows]

    def chain_ok(row, q, s, k, p, a):
        qv, sv, kv, pv, av = (num(row[i]) for i in (q, s, k, p, a))
        if None in (qv, sv, kv, pv, av):
            return False
        if kv == 0 and av == 0:
            return False
        return abs(qv * sv - kv) <= max(0.05, abs(kv) * 0.001) and abs(kv * pv - av) <= 0.05

    header_row = None
    header_map: dict[int, str] = {}
    for r in range(min(30, len(norm_rows))):
        labels = {c: re.sub(r"\s+", "", str(v)) for c, v in enumerate(norm_rows[r]) if isinstance(v, str) and v.strip()}
        vals = set(labels.values())
        has_amt = any("金额" in x for x in vals)
        has_price = any("单价" in x for x in vals)
        has_qty = any("数量" in x or "件数" in x for x in vals)
        if has_amt and has_price and has_qty:
            # avoid picking delivery note template header if followed by empty SUM only (still valid mapping)
            hm: dict[str, int] = {}
            for c, t in labels.items():
                tl = t.lower()
                if "型号" in t and "model" not in hm:
                    hm["model"] = c
                elif "名称" in t and "name" not in hm:
                    hm["name"] = c
                elif "日期" in t and "date" not in hm:
                    hm["date"] = c
                elif "规格" in t and "s" not in hm:
                    hm["s"] = c
                elif "单价" in t and "p" not in hm:
                    hm["p"] = c
                elif "金额" in t and "a" not in hm:
                    hm["a"] = c
                elif ("件" in t or "桶" in t or "件数" in t) and "数量" in t and "q" not in hm:
                    hm["q"] = c
                elif ("kg" in tl or t == "数量") and "k" not in hm:
                    hm["k"] = c
            if "q" not in hm and "k" in hm:
                pass
            if all(key in hm for key in ("q", "s", "k", "p", "a")) and len({hm[k_] for k_ in ("q", "s", "k", "p", "a")}) == 5:
                q, s, k, p, a = (hm[x] for x in ("q", "s", "k", "p", "a"))
                below = norm_rows[r + 1 :]
                hits = sum(1 for row in below if chain_ok(row, q, s, k, p, a))
                if hits >= 3 or (hits >= 1 and len(below) < 6):
                    header_row = r
                    header_map = hm
                    break

    if header_row is None:
        # brute-force pruned 5-column chain
        best = None
        best_hits = 3
        # candidate (k,p,a) triples
        triples = []
        for k in range(1, 14):
            for p in range(k + 1, 15):
                for a in range(p + 1, 17):
                    hits = 0
                    for row in norm_rows:
                        kv, pv, av = num(row[k]), num(row[p]), num(row[a])
                        if kv is None or pv is None or av is None or kv == 0:
                            continue
                        if abs(kv) < 1e7 and abs(kv * pv - av) <= max(0.05, abs(av) * 0.0005):
                            hits += 1
                    if hits >= 4:
                        triples.append((hits, k, p, a))
        triples.sort(reverse=True)
        for _, k, p, a in triples[:40]:
            for q in range(0, k - 1):
                for s in range(q + 1, k):
                    hits = 0
                    for row in norm_rows:
                        if chain_ok(row, q, s, k, p, a):
                            hits += 1
                    if hits > best_hits or (hits == best_hits and best is not None and a < best[5]):
                        best_hits = hits
                        best = (hits, q, s, k, p, a)
        if best:
            _, q, s, k, p, a = best
            header_map = {"q": q, "s": s, "k": k, "p": p, "a": a}
        else:
            return {"ok": False}

    q, s, k, p, a = (header_map[x] for x in ("q", "s", "k", "p", "a"))
    scan_start = (header_row + 1) if header_row is not None else 0
    # find date col by most parseable dates left of q
    date_scores = []
    yh = 2026
    for c in range(0, q):
        ds = sum(1 for row in norm_rows[scan_start:] if parse_date(row[c], yh) is not None)
        if ds > 0:
            date_scores.append((ds, c))
    date_col = max(date_scores)[1] if date_scores else 0

    if "name" in header_map:
        name_col = header_map["name"]
    else:
        name_col = q - 1 if q - 1 > date_col else k - 3

    if "model" in header_map:
        model_col = header_map["model"]
    else:
        # among cols left of name excluding date and immediate order_no col, prefer varied text/code values
        cand_best = None
        for c in range(0, max(1, name_col)):
            if c == date_col or c == date_col + 1:
                continue
            vals = [str(row[c]).strip() for row in norm_rows[scan_start:] if row[c] is not None and str(row[c]).strip()]
            if not vals:
                continue
            distinct = len(set(vals))
            if len(vals) >= 5 and distinct == 1:
                continue  # constant factory tag column (e.g. '澜宇')
            score = len(vals) + distinct
            if cand_best is None or score > cand_best[0]:
                cand_best = (score, c)
        model_col = cand_best[1] if cand_best else max(0, name_col - 3)

    order_col = date_col + 1 if date_col + 1 < model_col else max(0, date_col)
    return {
        "ok": True,
        "q": q, "s": s, "k": k, "p": p, "a": a,
        "date": date_col, "order_no": order_col, "model": model_col, "name": name_col,
        "header_row": header_row,
        "chain_ok": lambda row: chain_ok(row, q, s, k, p, a),
    }


def _return_chain_ok(row: list[Any], q: int, s: int, k: int, p: int, a: int) -> bool:
    """Negative return rows often write positive pieces × spec = |KG| while KG & amount are negative."""
    vals = [num(row[i]) for i in (q, s, k, p, a)]
    if any(v is None for v in vals):
        return False
    qv, sv, kv, pv, av = vals
    if kv >= 0 and av >= 0:
        return False
    return abs(qv * sv - abs(kv)) <= max(0.05, abs(kv) * 0.001) and abs(kv * pv - av) <= max(0.05, abs(av) * 0.001)


def parse_shipment_sheet_rows(wb, sheet: str, unit: str, source_file: str, year_hint: int | None = None) -> list[dict[str, Any]]:
    rows = read_rows(wb, sheet)
    cols = find_chain_columns(rows)
    if not cols.get("ok"):
        return []
    yh = year_hint or sheet_year_hint(sheet)
    q, s, k, p, a = (cols[x] for x in ("q", "s", "k", "p", "a"))
    mc, nc, dc, oc = (cols[x] for x in ("model", "name", "date", "order_no"))
    start = (cols["header_row"] + 1) if cols["header_row"] is not None else 0
    cur_date: dt.date | None = None
    out: list[dict[str, Any]] = []
    for idx in range(start, len(rows)):
        row = rows[idx]
        d = parse_date(row[dc], yh)
        if d is not None:
            cur_date = d
        if not (cols["chain_ok"](row) or _return_chain_ok(row, q, s, k, p, a)):
            continue
        label_zone = " ".join(str(x) for x in row[: q + 1] if isinstance(x, str))
        if "合计" in label_zone or "总计" in label_zone:
            continue
        qv, sv, kv, pv, av = (num(row[i]) for i in (q, s, k, p, a))
        raw_m = row[mc]
        extra_note = ""
        if isinstance(raw_m, str) and "\n" in raw_m.strip():
            lines = [x.strip() for x in raw_m.split("\n") if x.strip()]
            if len(lines) > 1 and not re.search(r"[A-Za-z0-9]", lines[1]):
                extra_note = lines[1]
        model_is_serial = isinstance(raw_m, (int, float)) and not isinstance(raw_m, bool) and 30000 < float(raw_m) < 60000
        model = "" if model_is_serial else clean_model(raw_m)
        name = str(row[nc] or "").strip().replace("\n", " ")
        ono_raw = row[oc]
        if isinstance(ono_raw, float) and ono_raw.is_integer():
            ono_raw = int(ono_raw)
        order_no = str(ono_raw or "").strip()
        notes = []
        for cc in range(a + 1, min(len(row), a + 6)):
            vv = row[cc]
            if isinstance(vv, str) and vv.strip() and num(vv) is None:
                notes.append(vv.strip().replace("\n", " "))
        if extra_note:
            notes.append(extra_note)
        notes = [n for n in notes if n not in (name, model)]
        anomalies = []
        if cur_date is not None and cur_date.year != yh and sheet_year_hint(sheet, yh) != 2026:
            if abs(cur_date.year - yh) <= 2:
                anomalies.append(f"表({yh}年)含{cur_date.year}年日期")
        if model_is_serial:
            anomalies.append("型号列疑为日期序列号已置空")
        elif not model:
            anomalies.append("无型号")
        is_ret = 1 if (av < 0 or kv < 0) else 0
        out.append({
            "unit": unit,
            "model": model,
            "name": name,
            "date": cur_date.isoformat() if cur_date else "",
            "order_no": order_no,
            "qty": qv, "spec": sv, "kg": kv, "price": pv, "amount": store.d2(av),
            "note": "；".join(notes)[:120],
            "is_return": is_ret,
            "sheet": sheet,
            "source_file": source_file,
            "source_row": idx + 1,
            "anomaly": ",".join(anomalies),
            "row_hash": store.row_hash(source_file, sheet, idx + 1, model, name, qv, kv, pv, av, order_no),
        })
    return out


def find_dn_sheet(wb) -> str | None:
    for sn in wb.sheetnames:
        ws = wb[sn]
        txt = " ".join(str(ws.cell(1, c).value or "") for c in range(1, 12))
        if "送货单" in txt:
            return sn
    return None


def parse_buyer_info(wb, dn_sheet: str) -> tuple[str, str]:
    ws = wb[dn_sheet]
    a2 = str(ws.cell(2, 1).value or "")
    m_b = re.search(r"购货单位(?:[（(]乙方[)）])?\s*[:：]\s*([^\s]+)", a2)
    m_c = re.search(r"联系人\s*[:：]\s*([^\s]+)", a2)
    buyer = m_b.group(1).strip() if m_b else ""
    contact = m_c.group(1).strip() if m_c else ""
    return buyer, contact


def _quote_title_date(rows: list[list[Any]], header_row: int, c: int = 0) -> str:
    for r in range(min(header_row - 1, len(rows) - 1), max(-1, header_row - 8), -1):
        if r < 0:
            break
        zone = [rows[r][cc] for cc in range(max(0, c - 1), min(len(rows[r]), c + 4)) if rows[r][cc] is not None]
        for v in zone:
            if isinstance(v, str) and ("报价" in v or "年" in v or "月" in v):
                m = re.search(r"(20\d{2})\s*[年./\-]\s*(\d{1,2})\s*(?:[月./\-]\s*(\d{1,2})\s*日?)?", v)
                if m:
                    try:
                        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)).isoformat()
                    except ValueError:
                        pass
                m2 = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日", v)
                if m2:
                    try:
                        return dt.date(2026, int(m2.group(1)), int(m2.group(2))).isoformat()
                    except ValueError:
                        pass
    return ""


def _is_quote_hdr_row(row: list[Any]) -> bool:
    return any(re.sub(r"\s+", "", str(v or "")) in ("型号", "产品型号") for v in row[:24])


def parse_quote_sheets(wb, source_file: str, unit: str = "") -> tuple[list[dict[str, Any]], list[str]]:
    quotes: list[dict[str, Any]] = []
    skipped: list[str] = []
    limit_row = 800
    for sn in wb.sheetnames:
        if "报价" not in sn:
            continue
        if "成本" in sn:
            skipped.append(f"{sn}(成本表非对外报价，跳过价格入库)")
            continue
        rows = read_rows(wb, sn, max_row=limit_row)
        hdr_rows = [r for r in range(min(limit_row, len(rows))) if _is_quote_hdr_row(rows[r])]
        hdr_set = set(hdr_rows)
        blocks = []
        for r in hdr_rows:
            row = rows[r]
            covered_until = -1
            for c, v in enumerate(row[:24]):
                t = re.sub(r"\s+", "", str(v or ""))
                if t not in ("型号", "产品型号") or c <= covered_until:
                    continue
                name_c = None
                for cc in range(c + 1, min(c + 4, 26)):
                    if "名称" in str(row[cc] or ""):
                        name_c = cc
                        break
                if name_c is None:
                    continue
                p_c, p_label = None, "报价"
                for cc in range(name_c + 1, min(name_c + 6, 28)):
                    ht = str(row[cc] or "").strip()
                    if "价" in ht and "成本" not in ht and "涨幅" not in ht:
                        p_c, p_label = cc, ht
                        break
                if p_c is None:
                    continue
                spec_c = None
                for cc in range(name_c + 1, p_c):
                    ht = str(row[cc] or "")
                    if "规格" in ht or "重量" in ht:
                        spec_c = cc
                        break
                # check owner/title above this block to avoid mixing another brand's quote (e.g. 美莱森报价 inside 澜宇报价)
                owner = ""
                for ur in range(r - 1, max(-1, r - 4), -1):
                    for cc in range(c, min(len(rows[ur]), p_c + 1)):
                        uv = rows[ur][cc]
                        if isinstance(uv, str) and uv.strip():
                            owner = uv.strip()
                            break
                    if owner:
                        break
                if unit and owner and "报价" in owner and unit[:2] not in owner and "美莱森" in owner:
                    skipped.append(f"{sn}第{owner}区块(标题为「{owner}」非本客户报价，避免串价跳过)")
                    covered_until = p_c
                    continue
                blocks.append((c, name_c, p_c, spec_c, r, p_label, owner))
                covered_until = p_c
        for c, name_c, p_c, spec_c, r, p_label, owner in blocks:
            qdate = _quote_title_date(rows, r, c)
            # block ends at next header row that covers this column, or after long blank stretch
            next_hdr = next((hr for hr in hdr_rows if hr > r and any(re.sub(r"\s+", "", str(rows[hr][cc] or "")) in ("型号", "产品型号") for cc in range(max(0, c - 1), min(len(rows[hr]), c + 2)))), limit_row)
            end_row = min(len(rows), next_hdr, r + 160)
            empty_streak = 0
            for idx in range(r + 1, end_row):
                row = rows[idx]
                pv = num(row[p_c]) if p_c < len(row) else None
                mv = row[c] if c < len(row) else None
                nv = row[name_c] if name_c < len(row) else None
                row_txt = str(mv or "") + str(nv or "")
                if "报价" in row_txt and pv is None:
                    break
                if pv is None and not str(mv or "").strip() and not str(nv or "").strip():
                    empty_streak += 1
                    if empty_streak >= 8:
                        break
                    continue
                empty_streak = 0
                if pv is None or not (0 < pv < 100000):
                    continue
                name = str(nv or "").strip().replace("\n", " ")
                if not name or "报价" in name or "合计" in name or "型号" in name:
                    continue
                model = "" if (isinstance(mv, (int, float)) and 30000 < float(mv) < 60000) else clean_model(mv)
                spec_v = num(row[spec_c]) if (spec_c is not None and spec_c < len(row)) else None
                spec_txt = str(row[spec_c]).strip() if (spec_c is not None and spec_c < len(row) and row[spec_c] is not None) else ""
                norm_m = primary_model(model) if model else ""
                rh = store.row_hash(source_file, sn, idx + 1, "quote", model, name, spec_txt, pv, p_label, c)
                desc = f"报价表「{sn}」{p_label}" + (f"（规格/重量列原值：{spec_txt}）" if spec_txt and spec_v is None else "")
                quotes.append({
                    "unit": unit,
                    "model_number": model,
                    "norm_model": norm_m,
                    "name": name,
                    "specification": spec_v,
                    "price": round(float(pv), 4),
                    "category": "油漆涂料",
                    "brand": "",
                    "description": desc,
                    "basis": "quote",
                    "source_file": source_file,
                    "source_sheet": sn,
                    "source_row": idx + 1,
                    "source_date": qdate,
                    "price_label": p_label,
                    "row_hash": rh,
                })
    return quotes, skipped


from .docx_parse import parse_docx_statement, parse_period_cutoff  # noqa: E402


def find_unit_workbook(source_dir: str | Path, unit_query: str) -> dict[str, Any]:
    q = re.sub(r"\s+", "", str(unit_query or ""))
    base = Path(source_dir)
    ship_dir = base / "26年出货单打印" if (base / "26年出货单打印").is_dir() else base
    files = sorted(p for p in ship_dir.glob("*.xlsx") if not p.name.startswith("~$"))
    scored = []
    for p in files:
        stem = p.stem.replace("、", "").strip()
        cands = {stem, stem.rstrip("1"), stem.replace("李总", "").replace("杨总", "")}
        for suf in ("家私", "电视柜"):
            if stem.endswith(suf):
                cands.add(stem[: -len(suf)])
        score = 0
        for c in cands:
            c = c.strip()
            if not c:
                continue
            if q == c:
                score = max(score, 100)
            elif q and (q in c or c in q):
                score = max(score, min(len(q), len(c)) * 3 + 10)
        if score:
            scored.append((score, p))
    scored.sort(key=lambda x: (-x[0], len(x[1].name)))
    if not scored:
        return {"ok": False, "error": f"未找到与「{unit_query}」匹配的客户工作簿", "available": [p.stem for p in files]}
    best_score = scored[0][0]
    tied = [p for s, p in scored if s == best_score and s >= 90]
    p = scored[0][1]
    wb = load_workbook(p, data_only=True)
    dn = find_dn_sheet(wb)
    wb.close()
    return {
        "ok": True,
        "path": str(p),
        "stem": p.stem,
        "dn_sheet": dn,
        "ambiguous": [x[1].stem for x in scored[:3]] if len(tied) > 1 and q not in [x[1].stem for x in scored] else [],
    }


def import_directory(user_id: int, source_dir: str | Path, files: list[str] | None = None) -> dict[str, Any]:
    base = Path(source_dir).expanduser()
    if not base.is_dir():
        return {"ok": False, "error": f"目录不存在：{source_dir}"}
    ship_dir = base / "26年出货单打印" if (base / "26年出货单打印").is_dir() else base
    stmt_dir = base / "26已打印对账单" if (base / "26已打印对账单").is_dir() else base
    lock_count = len(list(ship_dir.glob("~$*.xlsx")))
    wb_paths = sorted(p for p in ship_dir.glob("*.xlsx") if not p.name.startswith("~$"))
    if files:
        explicit = [Path(f) for f in files if str(f).lower().endswith(".xlsx") and not Path(f).name.startswith("~$")]
        if explicit:
            wb_paths = explicit
            ship_dir = wb_paths[0].parent

    t0 = store.now()
    products_added = 0
    deals_added = 0
    file_results: list[dict[str, Any]] = []
    dn_map: dict[str, Any] = store.get_kv(user_id, "dn_sheets", {}) or {}
    unit_aliases: dict[str, list[str]] = store.get_kv(user_id, "unit_aliases", {}) or {}

    conn = store.connect(user_id)
    try:
        for p in wb_paths:
            unit = p.stem.replace("、", "").strip()
            fr: dict[str, Any] = {"file": p.name, "ok": False, "unit": unit, "detail_sheets": [], "quote_rows": 0, "deal_rows": 0, "errors": []}
            try:
                wb = load_workbook(p, data_only=True)
                dn = find_dn_sheet(wb)
                dn_map[unit] = {"path": str(p), "sheet": dn or "", "stem": unit}
                buyer, contact = ("", "")
                if dn:
                    buyer, contact = parse_buyer_info(wb, dn)
                for alias in {unit, unit.rstrip("1"), buyer, contact}:
                    a_clean = str(alias or "").replace("、", "").strip()
                    if a_clean:
                        lst = unit_aliases.setdefault(a_clean, [])
                        if unit not in lst:
                            lst.append(unit)
                    if a_clean:
                        for suf in ("家私", "电视柜"):
                            if a_clean.endswith(suf) and len(a_clean) > len(suf):
                                short = a_clean[: -len(suf)]
                                lst = unit_aliases.setdefault(short, [])
                                if unit not in lst:
                                    lst.append(unit)
                skipped: list[str] = []
                quotes, qskip = parse_quote_sheets(wb, p.name, unit)
                skipped.extend(qskip)
                for q in quotes:
                    q["unit"] = unit
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO products(row_hash,unit,model_number,norm_model,name,specification,price,category,brand,description,basis,source_file,source_sheet,source_row,source_date,price_label,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            q["row_hash"], q["unit"], q["model_number"], q["norm_model"], q["name"], q["specification"], q["price"],
                            q["category"], q["brand"], q["description"], q["basis"], q["source_file"], q["source_sheet"],
                            q["source_row"], q["source_date"], q["price_label"], t0,
                        ),
                    )
                    products_added += cur.rowcount
                fr["quote_rows"] = len(quotes)
                for sn in wb.sheetnames:
                    if sn == dn or "报价" in sn or "成本" in sn or "回款" in sn or "材料" in sn or "尾数" in sn or "欠款" in sn:
                        continue
                    yh = sheet_year_hint(sn, 0)
                    row_unit = unit
                    if not yh:
                        # non-year sheet with a real 5-column chain is a sub-customer tab (e.g. 现金.xlsx 下的 杰尼熊/陈洪强)
                        items_probe = parse_shipment_sheet_rows(wb, sn, unit, p.name, None)
                        if not items_probe:
                            continue
                        row_unit = re.sub(r"\s+", "", sn)
                        items = items_probe
                        for it in items:
                            it["unit"] = row_unit
                    else:
                        items = parse_shipment_sheet_rows(wb, sn, unit, p.name, yh)
                    fr["deal_rows"] += len(items)
                    if items:
                        fr["detail_sheets"].append({"sheet": sn, "rows": len(items)})
                    for it in items:
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO shipment_items(row_hash,unit,model,name,biz_date,order_no,qty,spec,kg,price,amount,note,is_return,sheet,source_file,source_row,anomaly) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                it["row_hash"], it["unit"], it["model"], it["name"], it["date"], it["order_no"],
                                it["qty"], it["spec"], it["kg"], it["price"], it["amount"], it["note"],
                                it["is_return"], it["sheet"], it["source_file"], it["source_row"], it["anomaly"],
                            ),
                        )
                        deals_added += cur.rowcount
                        # deal price observations only from positive normal rows with price
                        if not it["is_return"] and it["price"] and it["price"] > 0:
                            cur2 = conn.execute(
                                "INSERT OR IGNORE INTO products(row_hash,unit,model_number,norm_model,name,specification,price,category,brand,description,basis,source_file,source_sheet,source_row,source_date,price_label,created_at) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (
                                    it["row_hash"], it["unit"], it["model"], primary_model(it["model"]), it["name"], it["spec"],
                                    it["price"], "油漆涂料", "", "出货成交明细价", "deal", it["source_file"], it["sheet"],
                                    it["source_row"], it["date"], "成交单价", t0,
                                ),
                            )
                            products_added += cur2.rowcount
                conn.commit()
                fr["ok"] = True
                fr["skipped_notes"] = skipped
                wb.close()
            except Exception as exc:  # isolate per-file failure
                conn.rollback()
                fr["errors"].append(str(exc)[:200])
            file_results.append(fr)

        # cache docx statements
        stmt_count = 0
        for dp in sorted(stmt_dir.glob("*.docx")):
            if dp.name.startswith("~$"):
                continue
            try:
                fh = store.sha256_file(dp)
                parsed = parse_docx_statement(dp)
                payload = store.json.dumps(parsed, ensure_ascii=False)
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO statements(file_hash,path,filename,mtime,payload) VALUES(?,?,?,?,?)",
                        (fh, str(dp), dp.name, dp.stat().st_mtime, payload),
                    )
                stmt_count += 1
            except Exception:
                pass

        total_products = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        distinct_units = conn.execute("SELECT COUNT(DISTINCT unit) FROM products").fetchone()[0]
        distinct_quote_units = conn.execute("SELECT COUNT(DISTINCT unit) FROM products WHERE basis='quote'").fetchone()[0]
        total_items = conn.execute("SELECT COUNT(*) FROM shipment_items").fetchone()[0]
        no_model_obs = conn.execute("SELECT COUNT(*) FROM products WHERE model_number='' ").fetchone()[0]
        no_model_dedup = conn.execute("SELECT COUNT(DISTINCT unit || '|' || name || '|' || COALESCE(specification,-1) || '|' || price) FROM products WHERE model_number='' ").fetchone()[0]
        # read-back sample check
        sample_rows = conn.execute("SELECT row_hash, price FROM products ORDER BY created_at DESC, row_hash LIMIT 5").fetchall()
        rb_ok = all(conn.execute("SELECT price FROM products WHERE row_hash=?", (r["row_hash"],)).fetchone()["price"] == r["price"] for r in sample_rows)
    finally:
        conn.close()

    store.set_kv(user_id, "source_dir", str(base))
    store.set_kv(user_id, "dn_sheets", dn_map)
    store.set_kv(user_id, "unit_aliases", unit_aliases)
    report = {
        "ok": True,
        "source_dir": str(base),
        "ship_dir": str(ship_dir),
        "workbook_files_total": len(wb_paths),
        "lock_files_skipped": lock_count,
        "files_ok": sum(1 for f in file_results if f["ok"]),
        "files_failed": sum(1 for f in file_results if not f["ok"]),
        "products_observations_total": total_products,
        "products_added_this_run": products_added,
        "units_in_products": distinct_units,
        "units_with_quote": distinct_quote_units,
        "shipment_items_total": total_items,
        "shipment_items_added_this_run": deals_added,
        "no_model_observations": no_model_obs,
        "statements_cached": stmt_count,
        "readback_verified": rb_ok,
        "files": file_results,
        "elapsed_sec": round(store.now() - t0, 2),
    }
    store.set_kv(user_id, "last_import_report", report)
    return report


def resolve_unit(user_id: int, query: str, source_dir: str | None = None) -> tuple[str | None, list[str]]:
    q = re.sub(r"\s+", "", str(query or "")).replace("客户", "")
    if not q:
        return None, []
    base = source_dir or store.get_kv(user_id, "source_dir", "")
    if base and Path(base).is_dir():
        res = find_unit_workbook(base, q)
        if res.get("ok"):
            return res["stem"], ([res["stem"]] if not res.get("ambiguous") else res["ambiguous"])
    conn = store.connect(user_id)
    try:
        units = [r[0] for r in conn.execute("SELECT DISTINCT unit FROM products").fetchall()]
    finally:
        conn.close()
    exact = [u for u in units if u == q]
    if exact:
        return exact[0], []
    subs = [u for u in units if q in u or u.replace("、", "") in q or (len(q) >= 2 and q[:2] in u)]
    if len(subs) == 1:
        return subs[0], []
    if subs:
        subs.sort(key=len)
        return subs[0], subs
    return None, []


def lookup_price(user_id: int, unit: str, model: str = "", name: str = "", spec: float | None = None) -> dict[str, Any]:
    """报价优先、正数成交兜底；退货不拉低价格；型号归一化匹配；无型号按名称+规格且互不覆盖。"""
    m = clean_model(model)
    pm = primary_model(m)
    conn = store.connect(user_id)
    try:
        rows = conn.execute(
            "SELECT * FROM products WHERE unit=? ORDER BY CASE WHEN basis='quote' THEN 0 ELSE 1 END, source_date DESC, "
            "CASE WHEN price_label LIKE '%单价%' THEN 0 WHEN price_label LIKE '%厂价%' THEN 1 WHEN price_label LIKE '%现金价%' THEN 2 ELSE 3 END, source_row ASC",
            (unit,),
        ).fetchall()
    finally:
        conn.close()

    def to_d(r):
        return {
            "price": float(r["price"]), "basis": r["basis"], "model_number": r["model_number"],
            "name": r["name"], "specification": r["specification"], "source_file": r["source_file"],
            "source_sheet": r["source_sheet"], "source_row": r["source_row"], "source_date": r["source_date"],
            "price_label": r["price_label"], "description": r["description"],
        }

    if m:
        exact_norm = [r for r in rows if r["norm_model"] == m or clean_model(r["model_number"]) == m]
        if exact_norm:
            return {"found": True, "matched_by": "客户+型号", "record": to_d(exact_norm[0]), "candidate_count": len(exact_norm)}
        if pm:
            pref = [r for r in rows if r["norm_model"] and (r["norm_model"].startswith(pm + "(") or pm.startswith(r["norm_model"] + "("))]
            pref = [r for r in pref if (r["norm_model"] == pm or r["norm_model"].startswith(pm + "(") or pm.startswith(r["norm_model"] + "("))]
            if pref:
                return {"found": True, "matched_by": "客户+型号归一化", "record": to_d(pref[0]), "candidate_count": len(pref)}
    if name:
        n_clean = str(name).strip()
        cand = [r for r in rows if r["name"] and (r["name"] == n_clean or n_clean in r["name"] or r["name"] in n_clean)]
        if spec is not None and cand:
            spec_c = [r for r in cand if r["specification"] is not None and abs(float(r["specification"]) - float(spec)) < 0.01]
            if spec_c:
                cand = spec_c
        if cand:
            return {"found": True, "matched_by": "客户+名称+规格", "record": to_d(cand[0]), "candidate_count": len(cand)}
    near = []
    for r in rows[:200]:
        if (pm and pm in r["norm_model"]) or (name and str(name)[:3] in (r["name"] or "")):
            near.append(to_d(r))
        if len(near) >= 5:
            break
    return {"found": False, "candidates": near, "message": f"{unit}未查到匹配单价，未编造价格"}
