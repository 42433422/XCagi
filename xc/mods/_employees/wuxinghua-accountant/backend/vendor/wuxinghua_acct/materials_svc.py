"""五星花材料采购应付对话解析与确认编排（写台账底层在 materials_ledger）。"""

from __future__ import annotations

import collections
import datetime as dt
import re
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

from . import store
from .materials_ledger import (  # noqa: F401
    S_MAT_DAILY, S_MAT_DETAIL, S_MAT_PAYABLE, SUP_ALIAS,
    _apply_material_to_copy, _clean_sup_name, _date_from_cell, _ensure_copy, _sup_keys_for_block,
    find_material_book, list_suppliers_from_book, match_supplier,
)
from .order_parse import _parse_items_regex, parse_line_edits


PENDING_KEY = "pending_material_draft"

def _lookup_mat_history(book_path: str | Path, sup_canon: str, item_name: str, model: str) -> dict[str, Any] | None:
    target = (model or item_name or "").strip().replace("：", ":")
    if not target:
        return None
    wb = load_workbook(book_path, read_only=True, data_only=True)
    ws = wb[S_MAT_DAILY]
    t_clean = re.sub(r"\s+", "", target).upper()
    exact_rows = []
    like_rows = []
    for r_idx, row in enumerate(ws.iter_rows(min_row=3, values_only=True), 3):
        fac = str(row[1] or "").strip()
        nm = str(row[2] or "").strip()
        if not nm or nm == "品名":
            continue
        n_clean = re.sub(r"\s+", "", nm.replace("：", ":")).upper()
        sp = row[4] if isinstance(row[4], (int, float)) else None
        pr = row[5] if isinstance(row[5], (int, float)) else None
        fac_hit = _clean_sup_name(sup_canon) in _clean_sup_name(fac) or _clean_sup_name(fac) in _clean_sup_name(sup_canon) or SUP_ALIAS.get(_clean_sup_name(fac)) == sup_canon
        if n_clean == t_clean and sp is not None and pr is not None:
            exact_rows.append((r_idx, fac, nm, float(sp), float(pr), fac_hit))
        elif (t_clean in n_clean or n_clean in t_clean) and len(t_clean) >= 3 and sp is not None and pr is not None:
            like_rows.append((r_idx, fac, nm, float(sp), float(pr), fac_hit))
    wb.close()

    pool = [x for x in exact_rows if x[5]] or exact_rows or [x for x in like_rows if x[5]] or like_rows
    if not pool:
        return None
    # rank (spec, price) by count then recency (row order)
    cnt: dict[tuple[float, float], list[int]] = collections.defaultdict(list)
    names = collections.Counter()
    for ri, fac, nm, sp, pr, _ in pool:
        cnt[(sp, pr)].append(ri)
        names[nm] += 1
    ranked = sorted(cnt.items(), key=lambda kv: (len(kv[1]), max(kv[1])), reverse=True)
    (sp, pr), rlist = ranked[0]
    return {
        "spec": sp, "price": pr, "sample_n": len(rlist),
        "ref": f"2026材料第{rlist[-1]}行等共{len(pool)}条同品名记录",
        "name": names.most_common(1)[0][0],
    }

def parse_material_items(base: str, sup_canon: str, msg: str) -> tuple[list[dict[str, Any]], list[str]]:
    src_book = find_material_book(base)
    segs = re.split(r"[,，、;；\n]+|另外|再加", msg)
    items: list[dict[str, Any]] = []
    notes: list[str] = []
    global_spec = None
    mg = re.search(r"(?:统一)?规格\s*[:：]?\s*(\d+(?:\.\d+)?)", msg)
    if mg:
        global_spec = float(mg.group(1))
    global_price = None
    mp = re.search(r"单价\s*[:：]?\s*(\d+(?:\.\d+)?)", msg)
    if mp:
        global_price = float(mp.group(1))

    for seg in segs:
        s = seg.strip()
        # strip prefix up to supplier or 入库/采购 verbs if it's the head segment
        s = re.sub(r"^.*?(?:入库|采购|买了|进了|进货|材料款|材料)\s*[:：]?\s*", "", s, count=1) if ("入库" in s or "采购" in s or "买了" in s or "进了" in s or "进货" in s or s.startswith("材料")) else s
        s = re.sub(r"^(?:供应商|厂名)\s*[:：]?\s*[^\s，,]+", "", s)
        it_list = _parse_items_regex(s)
        if it_list:
            for it in it_list:
                if not it.get("model") and it.get("name"):
                    it["model"] = it["name"]
                name = it.get("model") or it.get("name") or ""
                # Chinese-only material names like 二甲苯 aren't matched by model regex; extract token before qty
                if not name:
                    mn = re.search(r"([一-龥A-Za-z0-9+*-]{2,12})\s*\d+(?:\.\d+)?\s*桶", s)
                    if mn:
                        name = mn.group(1)
                it["name"] = name
                items.append(it)
        else:
            # Chinese name material like "二甲苯 4桶 单价6.5" or "二甲苯4桶"
            mn = re.search(r"([一-龥A-Za-z0-9+*-]{2,12})\s*(\d+(?:\.\d+)?)\s*桶", s)
            if mn and mn.group(1) not in ("材料款", "供应商", "已付款"):
                items.append({"model": mn.group(1), "name": mn.group(1), "qty": float(mn.group(2)), "spec": None, "price": None, "unit_name": "桶"})

    for it in items:
        if global_spec is not None and it.get("spec") is None:
            it["spec"] = global_spec
            it["spec_source"] = "对话统一规格"
        if global_price is not None and it.get("price") is None:
            it["price"] = global_price
            it["price_source"] = "对话统一单价"
        hist = _lookup_mat_history(src_book, sup_canon, it.get("name") or "", it.get("model") or "") if src_book else None
        if it.get("spec") is None and hist:
            it["spec"] = hist["spec"]
            it["spec_source"] = hist["ref"] + "众数规格"
        elif it.get("spec") is not None and not it.get("spec_source"):
            it["spec_source"] = "用户指定规格"
        if it.get("price") is None and hist:
            it["price"] = hist["price"]
            it["price_source"] = hist["ref"] + "众数单价"
        elif it.get("price") is not None and not it.get("price_source"):
            it["price_source"] = "用户指定单价"
        qty = float(it.get("qty") or 0)
        spec = float(it["spec"]) if it.get("spec") is not None else None
        pr = float(it["price"]) if it.get("price") is not None else None
        it["qty"] = qty
        it["spec"] = spec
        it["price"] = pr
        it["kg"] = round(qty * spec, 2) if spec is not None else None
        it["amount"] = round(qty * spec * pr, 2) if (spec is not None and pr is not None) else None
        it["model"] = str(it.get("model") or it.get("name") or "").replace("：", ":")
        it["name"] = str(it.get("name") or it["model"])
    return items, notes

def query_supplier(base: str, user_id: int, sup_query: str, month: int | None = None) -> dict[str, Any]:
    mod_copy = store.data_root(user_id) / "ledger_copies" / "26年材料总表.xlsx"
    book = mod_copy if mod_copy.is_file() else find_material_book(base)
    src_orig = find_material_book(base)
    if not book:
        return {"ok": False, "error": "未找到材料总表"}
    info = list_suppliers_from_book(book)
    m = match_supplier(info, sup_query)
    if not m.get("ok"):
        return m

    # numeric cells read from current book; formula cells read from pristine source caches (openpyxl strips caches on save)
    wbf_b = load_workbook(book, data_only=False)
    wbv_c = load_workbook(src_orig or book, data_only=True)

    def _nv(ws_name: str, r: int, c: int) -> Any:
        v = wbf_b[ws_name].cell(r, c).value
        if isinstance(v, (int, float)):
            return v
        cv = wbv_c[ws_name].cell(r, c).value if (r <= (wbv_c[ws_name].max_row or 0) and c <= (wbv_c[ws_name].max_column or 1)) else None
        return cv

    ws = wbf_b[S_MAT_DAILY]
    rows = []
    for r in range(3, (ws.max_row or 3) + 1):
        fac = str(ws.cell(r, 2).value or "").strip()
        nm = ws.cell(r, 3).value
        if not nm or nm == "品名" or not fac:
            continue
        fac_c = _clean_sup_name(fac)
        canon_c = _clean_sup_name(m["canonical"])
        if fac_c == canon_c or SUP_ALIAS.get(fac_c) == canon_c or (m.get("payable_name") and fac_c == _clean_sup_name(m["payable_name"])) or canon_c in fac_c:
            d = _date_from_cell(ws.cell(r, 1).value)
            if month and (not d or d.month != month):
                continue
            amt = _nv(S_MAT_DAILY, r, 7)
            q_v, s_v, p_v = ws.cell(r, 4).value, ws.cell(r, 5).value, ws.cell(r, 6).value
            if not isinstance(amt, (int, float)) and all(isinstance(x, (int, float)) for x in (q_v, s_v, p_v)):
                amt = round(float(q_v) * float(s_v) * float(p_v), 2)
            rows.append({
                "row": r, "date": d.isoformat() if d else str(ws.cell(r, 1).value or ""),
                "name": nm, "qty": q_v, "spec": s_v,
                "price": p_v, "amount": float(amt) if isinstance(amt, (int, float)) else None,
                "note": ws.cell(r, 8).value,
            })
    detail_bal = None
    if m.get("mc"):
        md = wbf_b[S_MAT_DETAIL]
        mc = m["mc"]
        wsrc_f = load_workbook(src_orig or book, data_only=False)
        mg_t = re.search(rf"(?<![A-Z]){get_column_letter(mc)}\$?(\d+)", str(wsrc_f[S_MAT_DETAIL]["G2"].value or ""))
        wsrc_f.close()
        lim_b = int(mg_t.group(1)) - 1 if mg_t else min(md.max_row or 200, 200)
        open_v = _nv(S_MAT_DETAIL, 5, mc + 2)
        open_v = float(open_v) if isinstance(open_v, (int, float)) else 0.0
        sm = sum(float(x) for r in range(6, lim_b + 1) if isinstance((x := _nv(S_MAT_DETAIL, r, mc)), (int, float)))
        sp = sum(float(x) for r in range(6, lim_b + 1) if isinstance((x := _nv(S_MAT_DETAIL, r, mc + 1)), (int, float)))
        detail_bal = round(open_v + sm - sp, 2)
    payable = None
    if m.get("payable_row_hint"):
        pr = m["payable_row_hint"]
        vals = [_nv(S_MAT_PAYABLE, pr, c) for c in (7, 8, 9)]
        if any(isinstance(x, (int, float)) for x in vals):
            payable = {"row": pr, "small_total": vals[0], "paid": vals[1], "remain": vals[2]}
    wbf_b.close()
    wbv_c.close()
    total_amt = round(sum(x["amount"] or 0.0 for x in rows), 2)
    return {
        "ok": True, "supplier": m["canonical"], "note": m.get("note") or "", "source": str(book),
        "row_count": len(rows), "total_amount": total_amt, "detail_balance": detail_bal,
        "payable": payable, "recent": rows[-6:],
    }

def monthly_summary(user_id: int, base: str, month: int, year: int = 2026) -> dict[str, Any]:
    from openpyxl.styles import Font
    mod_copy = store.data_root(user_id) / "ledger_copies" / "26年材料总表.xlsx"
    book = mod_copy if mod_copy.is_file() else find_material_book(base)
    src_orig = find_material_book(base)
    if not book:
        return {"ok": False, "error": "未找到材料总表"}
    wbf_m = load_workbook(book, data_only=False)
    wbv_m = load_workbook(src_orig or book, data_only=True)

    def _mnv(ws_name: str, r: int, c: int) -> Any:
        v = wbf_m[ws_name].cell(r, c).value
        if isinstance(v, (int, float)):
            return v
        cv = wbv_m[ws_name].cell(r, c).value if (r <= (wbv_m[ws_name].max_row or 0) and c <= (wbv_m[ws_name].max_column or 1)) else None
        return cv

    ws = wbf_m[S_MAT_DAILY]
    by_fac: dict[str, dict[str, float]] = collections.defaultdict(lambda: {"cnt": 0, "amount": 0.0})
    detail_rows = []
    for r in range(3, (ws.max_row or 3) + 1):
        fac = str(ws.cell(r, 2).value or "").strip()
        nm = ws.cell(r, 3).value
        if not fac or not nm or nm == "品名":
            continue
        d = _date_from_cell(ws.cell(r, 1).value)
        if not d or d.year != year or d.month != month:
            continue
        amt = _mnv(S_MAT_DAILY, r, 7)
        q_v, s_v, p_v = ws.cell(r, 4).value, ws.cell(r, 5).value, ws.cell(r, 6).value
        if not isinstance(amt, (int, float)) and all(isinstance(x, (int, float)) for x in (q_v, s_v, p_v)):
            amt = round(float(q_v) * float(s_v) * float(p_v), 2)
        am = float(amt) if isinstance(amt, (int, float)) else 0.0
        by_fac[fac]["cnt"] += 1
        by_fac[fac]["amount"] = round(by_fac[fac]["amount"] + am, 2)
        detail_rows.append([d.strftime("%Y-%m-%d"), fac, nm, q_v, s_v, p_v, am, ws.cell(r, 8).value])
    payables = []
    ap = wbf_m[S_MAT_PAYABLE]
    hdr_r = next((r for r in range(1, 10) if "客户" in str(ap.cell(r, 1).value or "")), 3)
    for r in range(hdr_r + 1, hdr_r + 30):
        av = _clean_sup_name(ap.cell(r, 1).value)
        if not av:
            continue
        if "合计" in av:
            break
        vals = [_mnv(S_MAT_PAYABLE, r, c) for c in (7, 8, 9)]
        payables.append([av, vals[0], vals[1], vals[2], ap.cell(r, 10).value])
    wbf_m.close()
    wbv_m.close()

    out_dir = store.data_root(user_id) / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{year}年{month}月材料月结汇总.xlsx"
    nwb = Workbook()
    s1 = nwb.active
    s1.title = f"{month}月供应商汇总"
    s1.append(["供应商", f"{year}年{month}月入库笔数", f"{month}月材料金额合计(元)"])
    for fac, d in sorted(by_fac.items(), key=lambda kv: -kv[1]["amount"]):
        s1.append([fac, d["cnt"], d["amount"]])
    s1.append(["合计", sum(v["cnt"] for v in by_fac.values()), round(sum(v["amount"] for v in by_fac.values()), 2)])
    for col, w in zip("ABC", (20, 20, 24)):
        s1.column_dimensions[col].width = w
    s2 = nwb.create_sheet(f"{month}月入库明细")
    s2.append(["日期", "厂名", "品名", "数量", "规格", "单价", "金额", "备注"])
    for row in detail_rows:
        s2.append(row)
    s3 = nwb.create_sheet("应付余款台账(最新表)")
    s3.append(["供应商", "小计", "已付款金额", "余款", "备注"])
    for row in payables:
        s3.append(row)
    for s in (s1, s2, s3):
        for c in s[1]:
            c.font = Font(bold=True)
    nwb.save(out)
    nwb.close()
    return {
        "ok": True, "file": str(out), "source": str(book), "year": year, "month": month,
        "count": len(detail_rows), "total_amount": round(sum(v["amount"] for v in by_fac.values()), 2),
        "by_supplier": [{"supplier": k, **v} for k, v in sorted(by_fac.items(), key=lambda kv: -kv[1]["amount"])],
        "payables_count": len(payables),
    }

def _parse_pay_amount(msg: str) -> float | None:
    s = msg.replace(",", "")
    me = re.search(r"(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)", s)
    if me:
        return float(me.group(1)) * (10000 if me.group(2) else 1)
    m = re.search(r"(?:付|付款|支付|付了|付给)\s*(?:材料款|货款|材料费)?\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)?", s)
    if m:
        v = float(m.group(1)) * (10000 if m.group(2) else 1)
        return v
    m2 = re.search(r"(\d+(?:\.\d+)?)\s*(万)\s*(?:元|块)?", s)
    if m2:
        return float(m2.group(1)) * 10000
    # fallback first non-year/90 number
    for m3 in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])", s):
        v = float(m3.group(1))
        if v not in (2026, 2025, 12, 11, 10, 9, 90) and v >= 10:
            return v
    return None

def handle_chat(user_id: int, base: str, msg: str, sess: dict[str, Any]) -> dict[str, Any] | None:
    compact = msg.replace(" ", "")
    # confirm pending material draft
    if compact in ("确认材料", "确认材料入账", "确认材料草稿", "确认入库", "确认材料付款", "确认付款入账", "确认付材料款"):
        pend = store.get_kv(user_id, PENDING_KEY, None)
        if not pend:
            return {"reply": "当前没有待确认的材料草稿。请先发送材料入库或付材料款指令，核对草稿后回复「确认材料入账」。", "intent": "material_none"}
        res = _apply_material_to_copy(user_id, base, pend)
        store.set_kv(user_id, PENDING_KEY, None)
        if not res.get("ok"):
            return {"reply": f"材料写入未通过回读或原文件保护校验（未记为完成）：{res}", "intent": "material_fail"}
        kind_txt = "材料入库" if pend["kind"] == "inbound" else "材料付款"
        lines = [f"已确认入账{kind_txt}：供应商「{pend['supplier_canonical']}」，日期 {pend['date']}，单号批次 `{(pend.get('batch_id') or '')[:8]}`。"]
        if pend["kind"] == "inbound":
            tot = pend.get("total_amount", 0)
            lines.append(f"本次材料款合计 **{store.fmt_money(tot)} 元**（桶数×规格×单价明细见下）。")
            for it in (pend.get("items") or [])[:20]:
                lines.append(f"· {it['model']}：{it['qty']:g}桶 × {it['spec']:g}KG × {it['price']:g}元 = **{store.fmt_money(it['amount'])} 元**（{it.get('spec_source') or ''}；{it.get('price_source') or ''}）")
        else:
            lines.append(f"本次已付款 **{store.fmt_money(pend['pay_amount'])} 元**（付款方：{pend.get('payer') or '我方'}），冲减供应商余款与结存。")
        if res.get("bal_before") is not None:
            lines.append(f"「{S_MAT_DETAIL}」该供应商结存：{store.fmt_money(res['bal_before'])} → **{store.fmt_money(res['bal_after'])} 元**（规则：上行结存 + 本行材料款 − 本行已付款）。")
        if res.get("payable_after"):
            pa = res["payable_after"]
            lines.append(f"「{S_MAT_PAYABLE}」月结表第 {pa['row']} 行：小计 {store.fmt_money(pa['small_total'])}、已付款 {store.fmt_money(pa['paid'])}、余款 **{store.fmt_money(pa['remain'])} 元**。")
        if res.get("month_note"):
            lines.append("说明：" + res["month_note"])
        lines.append(f"Mod 台账副本：{res['file']}\n（写后回读一致={res['readback_verified']}，桌面原文件 sha256 未变={res['source_original_untouched']}）")
        return {"reply": "\n".join(lines), "intent": "material_confirm", "files": [res["file"]]}

    # cancel
    if compact in ("取消材料草稿", "取消材料"):
        store.set_kv(user_id, PENDING_KEY, None)
        return {"reply": "已取消当前待确认材料草稿（未写任何文件）。", "intent": "material_cancel"}

    # monthly summary
    if "材料" in compact and ("月结汇总" in compact or ("月结" in compact and "汇总" in compact)):
        m = re.search(r"(\d{1,2})\s*月", msg)
        month = int(m.group(1)) if m else int(profiles_month(base))
        year_m = re.search(r"(20\d{2})\s*年", msg)
        year = int(year_m.group(1)) if year_m else 2026
        r = monthly_summary(user_id, base, month, year)
        if not r.get("ok"):
            return {"reply": r["error"], "intent": "material_summary_fail"}
        lines = [f"已生成 {year}年{month}月 材料月结汇总（只读台账后写出新汇总文件，源文件未改）："]
        lines.append(f"{month}月入库明细共 {r['count']} 笔，金额合计 **{store.fmt_money(r['total_amount'])} 元**。按供应商前五：")
        for s in r["by_supplier"][:5]:
            lines.append(f"· {s['supplier']}：{s['cnt']} 笔，{store.fmt_money(s['amount'])} 元")
        lines.append(f"同时附上「应付余款台账」页（{r['payables_count']} 个供应商的小计/已付款/余款）。\n文件：{r['file']}")
        return {"reply": "\n".join(lines), "intent": "material_monthly_summary", "files": [r["file"]]}

    # pending draft line edit: 第1行规格180 / 第2行单价8.5
    edits = parse_line_edits(msg)
    pend_edit = store.get_kv(user_id, PENDING_KEY, None)
    if edits and pend_edit and pend_edit.get("kind") == "inbound" and pend_edit.get("items") and not compact.startswith("确认"):
        items_e = list(pend_edit["items"])
        changed = []
        for idx_e, fld, val in edits:
            if 1 <= idx_e <= len(items_e):
                items_e[idx_e - 1] = dict(items_e[idx_e - 1])
                items_e[idx_e - 1][fld] = val
                if fld == "spec":
                    items_e[idx_e - 1]["spec_source"] = "对话修改规格"
                elif fld == "price":
                    items_e[idx_e - 1]["price_source"] = "对话修改单价"
                it_e = items_e[idx_e - 1]
                if it_e.get("spec") is not None and it_e.get("price") is not None:
                    it_e["kg"] = round(float(it_e["qty"]) * float(it_e["spec"]), 2)
                    it_e["amount"] = round(it_e["kg"] * float(it_e["price"]), 2)
                changed.append(f"第{idx_e}行{fld}→{val}")
        if changed:
            pend_edit["items"] = items_e
            pend_edit["total_amount"] = round(sum(float(x.get("amount") or 0) for x in items_e), 2)
            store.set_kv(user_id, PENDING_KEY, pend_edit)
            lines = [f"已按 {'，'.join(changed)} 重算待确认材料入库草稿（供应商 {pend_edit['supplier_canonical']}）："]
            for i, it in enumerate(items_e, 1):
                lines.append(f"第{i}行 {it['model']}：{it['qty']:g}桶 × {it['spec']:g}KG × {it['price']:g}元 = **{store.fmt_money(it['amount'] or 0)} 元**")
            lines.append(f"合计 **{store.fmt_money(pend_edit['total_amount'])} 元**。回复「确认材料入账」写入 Mod 副本。")
            return {"reply": "\n".join(lines), "intent": "material_edit_draft"}

    # supplier balance query (strictly material/supplier only; never customer receivable 欠款)
    if ("余款" in compact or "结存" in compact or "欠款" in compact) and ("材料" in compact or "供应商" in compact):
        # guard against customer receivables 欠款 questions (handled by brain customer statements)
        if "客户" in compact and "材料" not in compact and "供应商" not in compact:
            return None
        sup_guess = _extract_sup_query(base, msg)
        if sup_guess:
            r = query_supplier(base, user_id, sup_guess)
            if not r.get("ok"):
                return {"reply": r["error"], "intent": "material_query_fail"}
            lines = [f"供应商「{r['supplier']}」材料款与余款台账（数据源：{Path(r['source']).name}）："]
            if r.get("note"):
                lines.append(r["note"])
            lines.append(f"「{S_MAT_DAILY}」记录 {r['row_count']} 笔，材料金额合计 **{store.fmt_money(r['total_amount'])} 元**。")
            if r.get("detail_balance") is not None:
                lines.append(f"「{S_MAT_DETAIL}」该户最新结存（逐行 上行结存+材料款−已付款）：**{store.fmt_money(r['detail_balance'])} 元**。")
            if r.get("payable"):
                pa = r["payable"]
                lines.append(f"「{S_MAT_PAYABLE}」第{pa['row']}行：小计 {store.fmt_money(pa['small_total'] or 0)}，已付款 {store.fmt_money(pa['paid'] or 0)}，余款 **{store.fmt_money(pa['remain'] or 0)} 元**。")
            if r["recent"]:
                lines.append("最近明细：")
                for it in r["recent"]:
                    lines.append(f"· {it['date']} {it['name']} {it['qty']}×{it['spec']}×{it['price']} = {store.fmt_money(it['amount'] or 0)}元" + (f"（{it['note']}）" if it.get("note") else ""))
            return {"reply": "\n".join(lines), "intent": "material_balance"}

    # inbound / payment draft creation gate
    is_pay = (
        bool(re.search(r"付[^，。,；\d]{0,10}(材料款|材料费)", compact))
        or any(w in compact for w in ("付材料款", "付材料费", "付材料货款", "材料付款", "支付材料款"))
        or ("供应商" in compact and "付" in compact)
    )
    if is_pay and "余款" not in compact and "结存" not in compact:
        sup_q = _extract_sup_query(base, msg)
        amt = _parse_pay_amount(msg)
        if not sup_q or amt is None:
            return {"reply": "材料付款草稿需要「供应商 + 付款金额」。例如：「付方鑫材料款 20000 元」或「付给溶渝达材料款 5万元，贾总付」。回复「确认材料入账」后写入 Mod 台账副本。", "intent": "material_pay_need"}
        info_b = find_material_book(base)
        sup_info = list_suppliers_from_book(info_b) if info_b else {"detail_blocks": [], "payable_names": []}
        m = match_supplier(sup_info, sup_q)
        if not m.get("ok"):
            return {"reply": m["error"], "intent": "material_pay_sup_fail"}
        d_str = _extract_date(msg)
        payer = "贾总" if "贾总" in msg else ("李总" if "李总" in msg else "")
        draft = {
            "kind": "payment", "supplier_canonical": m["canonical"], "canonical_name": m["canonical"],
            "mc": m.get("mc"), "pay_amount": round(amt, 2), "date": d_str, "payer": payer,
            "note": f"{payer}付材料款" if payer else "付材料款",
            "batch_id": store.row_hash(sup_q, amt, store.now()),
        }
        store.set_kv(user_id, PENDING_KEY, draft)
        pre = query_supplier(base, user_id, m["canonical"])
        cur_bal_txt = f"当前台账该户结存约 {store.fmt_money(pre['detail_balance'])} 元；" if pre.get("ok") and pre.get("detail_balance") is not None else ""
        return {
            "reply": (
                f"已生成【材料付款草稿】（尚未写入任何文件）：\n"
                f"· 供应商：{m['canonical']}" + (f"（{m['note']}）" if m.get("note") else "") + "\n"
                f"· 付款金额：{store.fmt_money(amt)} 元，日期 {d_str}，付款方：{payer or '我方'}\n"
                f"· 确认后效果：{cur_bal_txt}「2026年材料明细」已付款列 +{store.fmt_money(amt)}、结存相应冲减；「2026年应付款」已付款增加、余款减少。\n"
                "核对无误回复 **「确认材料入账」** 写入 Mod 副本（不碰桌面原文件）；回复「取消材料草稿」放弃。"
            ),
            "intent": "material_pay_draft",
        }

    is_in = any(w in compact for w in ("材料入库", "材料采购", "采购材料", "材料进货", "进材料", "买材料", "材料款入账")) or (
        "材料" in compact and any(w in compact for w in ("入库", "进货", "采购", "进了", "买了"))
    )
    if not is_in:
        # Also support "方鑫 材料款 12000元" style lump entry
        if "材料款" in compact and "欠" not in compact and "查" not in compact and "多少" not in compact and ("记" in compact or "入" in compact or "加" in compact or "应付" in compact):
            sup_g = _extract_sup_query(base, msg)
            m_amt = re.search(r"材料款\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(万)?", msg.replace(",", ""))
            if sup_g and m_amt:
                lump = float(m_amt.group(1)) * (10000 if m_amt.group(2) else 1)
                info_b = find_material_book(base)
                sup_info = list_suppliers_from_book(info_b) if info_b else {"detail_blocks": [], "payable_names": []}
                mm = match_supplier(sup_info, sup_g)
                if mm.get("ok"):
                    d_str = _extract_date(msg)
                    paid_full = any(w in compact for w in ("已付清", "已付款", "贾总已付", "贾总付", "现金付清"))
                    payer = "贾总" if "贾总" in compact else ""
                    draft = {
                        "kind": "inbound", "supplier_canonical": mm["canonical"], "canonical_name": mm["canonical"],
                        "mc": mm.get("mc"), "items": [], "lump_amount": round(lump, 2), "total_amount": round(lump, 2),
                        "date": d_str, "month": int(d_str[5:7]), "payer": payer if paid_full else "", "note": "材料款总额登记",
                        "batch_id": store.row_hash(sup_g, lump, store.now()),
                    }
                    store.set_kv(user_id, PENDING_KEY, draft)
                    return {
                        "reply": (
                            f"已生成【材料款总额入库草稿】（未写文件）：\n· 供应商：{mm['canonical']}\n"
                            f"· 材料款：{store.fmt_money(lump)} 元，月份 {int(d_str[5:7])} 月\n"
                            "· 说明：按给定材料款总额登记（品名标注「按总额登记」，数量1×规格1×单价=总额），确认后同步「2026材料」「2026年材料明细」「2026年应付款」并更新结存与余款。\n"
                            "回复 **「确认材料入账」** 写入 Mod 副本；「取消材料草稿」放弃。"
                        ),
                        "intent": "material_lump_draft",
                    }
        return None

    sup_q = _extract_sup_query(base, msg)
    if not sup_q:
        return {"reply": "材料入库指令里没识别到供应商名称。请写明供应商，例如：「方鑫材料入库：FX-988 5桶×220KG 单价8.9」。", "intent": "material_in_need_sup"}
    info_b = find_material_book(base)
    if not info_b:
        return {"reply": f"源目录 {base} 下找不到 26年材料总表.xlsx，无法生成材料入库草稿。", "intent": "material_no_book"}
    sup_info = list_suppliers_from_book(info_b)
    m = match_supplier(sup_info, sup_q)
    if not m.get("ok"):
        return {"reply": m["error"], "intent": "material_in_sup_fail"}

    # support edits on last pending draft ("第1行规格180" / "第2行单价8.5") when user explicitly says 改规格/改单价 with a pending material draft
    items, _ = parse_material_items(base, m["canonical"], msg)
    items = [it for it in items if it.get("model")]
    if not items:
        return {
            "reply": "已识别材料供应商但未解析出桶数明细。两种写法都可以：\n1）逐桶明细：「方鑫材料入库：FX-988 5桶×220KG 单价8.9，FX-6102 2桶×210KG 单价9.6」（未写规格单价会按历史众数补全并标注来源）\n2）总额月结：「方鑫材料款 15000 元入账」",
            "intent": "material_in_need_items",
        }
    missing = [it for it in items if it.get("spec") is None or it.get("price") is None]
    if missing:
        ms_txt = "、".join(f"{it['model']}（{'缺规格' if it.get('spec') is None else ''}{'缺单价' if it.get('price') is None else ''}）" for it in missing)
        return {
            "reply": f"以下材料在「2026材料」历史里也没查到可靠的规格/单价：{ms_txt}。按铁律绝不猜价——请在指令里补上规格与单价（如「规格180 单价7.1」），再生成草稿。",
            "intent": "material_missing_price",
        }

    d_str = _extract_date(msg)
    total_amt = round(sum(float(it["amount"] or 0) for it in items), 2)
    paid_full = any(w in compact for w in ("已付清", "贾总已付", "贾总付", "贾总付的", "李总已付", "现款已付", "已付款"))
    payer = "贾总" if "贾总" in compact else ("李总" if "李总" in compact else "")
    draft = {
        "kind": "inbound", "supplier_canonical": m["canonical"], "canonical_name": m["canonical"],
        "mc": m.get("mc"), "items": items, "total_amount": total_amt, "date": d_str, "month": int(d_str[5:7]),
        "payer": payer if paid_full else "", "paid_full": paid_full,
        "note": (f"{payer}已付" if paid_full and payer else ("已付清" if paid_full else "材料采购入库")),
        "batch_id": store.row_hash(sup_q, total_amt, store.now()),
    }
    store.set_kv(user_id, PENDING_KEY, draft)
    lines = [f"已生成【材料入库草稿】（尚未写入任何文件）：供应商 **{m['canonical']}**，日期 {d_str}" + (f"（{m['note']}）" if m.get("note") else "") + "："]
    for i, it in enumerate(items, 1):
        lines.append(f"第{i}行 {it['model']}：{it['qty']:g}桶 × {it['spec']:g}KG × {it['price']:g}元/KG = **{store.fmt_money(it['amount'])} 元**（规格：{it.get('spec_source') or ''}；单价：{it.get('price_source') or ''}）")
    lines.append(f"材料款合计 **{store.fmt_money(total_amt)} 元**。")
    if paid_full:
        # adjust detail rows for paid_full so net balance change = 0 (debt incurred & settled on same entry)
        lines.append(f"已注明「{payer or '全额'}已付」：确认后已付款列同记 {store.fmt_money(total_amt)} 元，应付结存净增加 0 元（原表「贾总已付款」业务口径）。")
        # pre-adjust items representation via special flag in _apply: handled by setting pay on items? Keep explicit field
        draft["pay_also"] = total_amt
        store.set_kv(user_id, PENDING_KEY, draft)
    else:
        lines.append("未注明已付，按赊购挂应付：已付款 0，结存增加本笔材料款。")
    lines.append("可回复「第1行规格180」「第2行单价7.1」微调（发「确认材料入账」前若修改过会重出草稿）。确认无误回复 **「确认材料入账」** 写入 Mod 副本；「取消材料草稿」放弃。")
    return {"reply": "\n".join(lines), "intent": "material_in_draft"}

def profiles_month(_base: str) -> int:
    return dt.date.today().month

def _extract_date(msg: str) -> str:
    m = re.search(r"(20\d{2})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})\s*日?", msg)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            pass
    m2 = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日", msg)
    if m2:
        try:
            return dt.date(2026, int(m2.group(1)), int(m2.group(2))).isoformat()
        except ValueError:
            pass
    return dt.date.today().isoformat()

def _extract_sup_query(base: str, msg: str) -> str | None:
    book = find_material_book(base)
    candidates: list[str] = []
    if book:
        try:
            info = list_suppliers_from_book(book)
            candidates += [nm for nm, _ in info["detail_blocks"]]
            candidates += [nm for _, nm in info["payable_names"]]
        except Exception:
            pass
    candidates += ["方鑫", "溶渝达", "蓉渝达", "新格峰", "欣格峰", "广汉", "猴圣", "赵永平", "黄毅", "劲松", "普司登", "江盈", "李峰", "三木", "圣东", "国圣", "同盛隆"]
    # prefer longest match present in message
    hits = [c for c in set(candidates) if len(c) >= 2 and c in msg]
    if hits:
        return max(hits, key=len)
    m = re.search(r"(?:付给|付|给)\s*([一-龥]{2,8})\s*(?:材料款|货款|付)", msg)
    if m:
        return m.group(1)
    m2 = re.search(r"([一-龥]{2,6})\s*(?:材料入库|材料采购|采购材料|材料款)", msg)
    if m2:
        return m2.group(1)
    return None
