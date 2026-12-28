"""材料采购应付闭环：材料入库→草稿→确认写 Mod 副本（材料明细账/供应商结存/月结应付）→付款冲减→余款与月结汇总。"""

from __future__ import annotations

import collections
import datetime as dt
import re
from copy import copy
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.utils.datetime import from_excel

from . import store
from .order_parse import _parse_items_regex, parse_line_edits

S_MAT_DAILY = "2026材料"
S_MAT_DETAIL = "2026年材料明细"
S_MAT_PAYABLE = "2026年应付款"
PENDING_KEY = "pending_material_draft"

SUP_ALIAS = {
    "蓉渝达": "溶渝达",
    "新格峰": "欣格峰",
}


def find_material_book(source_dir: str) -> Path | None:
    base = Path(source_dir)
    for cand in (base / "26年材料总表.xlsx",):
        if cand.is_file():
            return cand
    if base.is_dir():
        for p in sorted(base.glob("*材料总表*.xlsx")):
            if not p.name.startswith("~$") and not p.name.startswith("."):
                return p
        for p in sorted(base.rglob("*材料总表*.xlsx")):
            if not p.name.startswith("~$") and not p.name.startswith("."):
                return p
    return None


def _clean_sup_name(s: Any) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _sup_keys_for_block(raw_name: str) -> list[str]:
    base = _clean_sup_name(raw_name)
    keys = [base] if base else []
    for inner in re.findall(r"[（(]([^）)]+)[）)]", raw_name or ""):
        if _clean_sup_name(inner):
            keys.append(_clean_sup_name(inner))
    for part in re.split(r"[、,，/]", base):
        if len(part) >= 2:
            keys.append(part)
    return list(dict.fromkeys(keys))


def list_suppliers_from_book(book_path: str | Path) -> dict[str, Any]:
    wb = load_workbook(book_path, read_only=True, data_only=False)
    md = wb[S_MAT_DETAIL]
    detail_blocks = []
    for r4 in md.iter_rows(min_row=4, max_row=4, values_only=False):
        mcols = [c.column for c in r4 if str(c.value or "").strip() == "材料款"]
        for mc in mcols:
            raw_nm = md.cell(3, mc).value
            # row3 merged title may sit on mc itself (verified); fall back to nearest non-empty in mc..mc+5
            if not raw_nm:
                for cc in range(mc, min(mc + 6, md.max_column + 1)):
                    if md.cell(3, cc).value:
                        raw_nm = md.cell(3, cc).value
                        break
            nm = _clean_sup_name(raw_nm)
            if nm and nm != "None":
                detail_blocks.append((nm, mc))
    ap = wb[S_MAT_PAYABLE]
    payable_names = []
    for r in range(4, min(ap.max_row or 25, 25) + 1):
        v = ap.cell(r, 1).value
        if isinstance(v, str) and _clean_sup_name(v) and v.strip() != "客户名" and "合计" not in v:
            # only first (top/latest) table block rows 4..20
            payable_names.append((r, _clean_sup_name(v)))
    wb.close()
    return {"detail_blocks": detail_blocks, "payable_names": payable_names}


def match_supplier(suppliers_info: dict[str, Any], query: str) -> dict[str, Any]:
    q = _clean_sup_name(query)
    if not q:
        return {"ok": False, "error": "未识别供应商名称", "need": "supplier"}
    q_canon = SUP_ALIAS.get(q, q)
    detail_blocks: list[tuple[str, int]] = suppliers_info["detail_blocks"]
    payable_names: list[tuple[int, str]] = suppliers_info["payable_names"]

    # 1) exact match on detail block name (or alias canonical)
    exact = [(nm, mc) for nm, mc in detail_blocks if nm == q or nm == q_canon]
    if not exact:
        exact = [(nm, mc) for nm, mc in detail_blocks if q in _sup_keys_for_block(nm) or q_canon in _sup_keys_for_block(nm)]
    if not exact:
        # substring match both ways (min len 2)
        subs = [(nm, mc) for nm, mc in detail_blocks if len(q) >= 2 and (q in nm or (nm in q and len(nm) >= 2))]
        if len(subs) == 1:
            exact = subs
        elif len(subs) > 1:
            return {"ok": False, "error": f"供应商「{q}」匹配到多个户头：{'、'.join(n for n, _ in subs)}，请写全名确认", "candidates": [n for n, _ in subs]}

    if not exact:
        # maybe supplier only appears in 2026材料 or 应付款
        for r, nm in payable_names:
            if nm == q or nm == q_canon or q_canon in nm:
                return {"ok": True, "canonical": nm, "mc": None, "payable_row_hint": r, "payable_name": nm, "note": f"该供应商在「2026年应付款」第{r}行，未在「2026年材料明细」建独立横向块"}
        return {
            "ok": False,
            "error": f"材料台账中未找到供应商「{q}」（避免写错户头，未擅自新建）。现有户头示例："
            + "、".join(nm for nm, _ in detail_blocks[:16]),
        }

    nm, mc = exact[0]
    if len(exact) > 1:
        # prefer exact canonical match if present
        pref = [e for e in exact if e[0] == q_canon]
        if len(pref) == 1:
            nm, mc = pref[0]
        else:
            return {"ok": False, "error": f"供应商「{q}」对应多个明细块：{'、'.join(n for n, _ in exact)}", "candidates": [n for n, _ in exact]}

    payable_row = None
    payable_name = None
    for r, pn in payable_names:
        if pn == nm or pn == q or pn == q_canon:
            payable_row, payable_name = r, pn
            break
    if payable_row is None:
        for r, pn in payable_names:
            if len(pn) >= 2 and (pn in nm or nm in pn or pn == SUP_ALIAS.get(q, "")):
                payable_row, payable_name = r, pn
                break
    note = f"供应商别名归一：「{q}」→ 台账户头「{nm}」" if q != nm else ""
    return {"ok": True, "canonical": nm, "mc": mc, "payable_row_hint": payable_row, "payable_name": payable_name, "note": note}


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


def _ensure_copy(user_id: int, base: str, book_name: str = "26年材料总表.xlsx") -> tuple[Path, Path]:
    src = find_material_book(base)
    if not src:
        raise FileNotFoundError(f"未找到材料总表：{base}")
    ldir = store.data_root(user_id) / "ledger_copies"
    ldir.mkdir(parents=True, exist_ok=True)
    dst = ldir / book_name
    if not dst.exists():
        import shutil
        shutil.copy2(src, dst)
    return src, dst


def _date_from_cell(v: Any) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    if isinstance(v, (int, float)) and 30000 < v < 60000:
        try:
            d = from_excel(v)
            return d.date() if isinstance(d, dt.datetime) else d
        except Exception:
            return None
    if isinstance(v, str):
        m = re.search(r"(\d{1,2})\s*[月/-]\s*(\d{1,2})", v)
        if m:
            try:
                return dt.date(2026, int(m.group(1)), int(m.group(2)))
            except ValueError:
                return None
    return None


def _apply_material_to_copy(user_id: int, base: str, draft: dict[str, Any]) -> dict[str, Any]:
    src, dst = _ensure_copy(user_id, base)
    src_hash_before = store.sha256_file(src)
    sup = draft["supplier_canonical"]
    mc = draft.get("mc")
    sup_name = draft.get("canonical_name") or sup
    kind = draft["kind"]  # inbound / payment
    op_date = draft["date"]
    try:
        d_obj = dt.date.fromisoformat(op_date)
    except ValueError:
        d_obj = dt.date.today()
    month = int(draft.get("month") or d_obj.month)
    payer = draft.get("payer") or ""
    extra_note = draft.get("note") or ""

    wb = load_workbook(dst)
    wbv = load_workbook(src, data_only=True)  # pristine source caches (openpyxl strips caches when saving dst)
    wbf_src = load_workbook(src, data_only=False)  # pristine source formulas for total anchors

    # 1) 2026材料 daily sheet (append after last row with factory/name, skipping merged ranges)
    md_daily = wb[S_MAT_DAILY]
    md_daily_v = wbv[S_MAT_DAILY]
    last_data = 2
    for r in range(3, (md_daily.max_row or 3) + 1):
        if md_daily.cell(r, 2).value and md_daily.cell(r, 3).value and str(md_daily.cell(r, 3).value).strip() != "品名":
            last_data = r
    target_rows: list[int] = []
    new_daily_sum = 0.0
    daily_added_rows = []
    if kind == "inbound" and draft.get("items"):
        rows_plan = [
            (it["name"] or it["model"], it["qty"], it.get("spec") or 1, it.get("price") or 0, it.get("amount") or 0, it.get("note") or "")
            for it in draft["items"]
        ]
    elif kind == "inbound":
        lump = float(draft.get("lump_amount") or 0)
        rows_plan = [(f"{month}月材料款（按总额登记）", 1, 1, lump, lump, "对话按材料款总额登记（非逐桶明细）")]
    else:
        rows_plan = []

    note_append = extra_note + (f"（{payer}付）" if payer and payer not in extra_note else "")
    for idx, (nm, qty, spec, pr, amt, it_note) in enumerate(rows_plan):
        rr = last_data + 1 + idx
        for mrg in md_daily.merged_cells.ranges:
            if mrg.min_row <= rr <= mrg.max_row:
                rr = mrg.max_row + 1
        # find first truly empty row >= rr
        while any(md_daily.cell(rr, cc).value is not None for cc in range(1, 8)):
            rr += 1
        tmpl_r = min(last_data, max(3, last_data))
        for cc in range(1, 9):
            src_c = md_daily.cell(tmpl_r, cc)
            dst_c = md_daily.cell(rr, cc)
            if src_c.has_style:
                dst_c._style = copy(src_c._style)
        md_daily.cell(rr, 1).value = dt.datetime(d_obj.year, d_obj.month, d_obj.day)
        md_daily.cell(rr, 1).number_format = "yyyy/m/d"
        md_daily.cell(rr, 2).value = sup_name
        md_daily.cell(rr, 3).value = nm
        md_daily.cell(rr, 4).value = qty
        md_daily.cell(rr, 5).value = spec
        md_daily.cell(rr, 6).value = pr
        md_daily.cell(rr, 7).value = round(float(amt), 2)
        note_txt = " ".join(x for x in (it_note, note_append) if x).strip()
        md_daily.cell(rr, 8).value = note_txt or None
        new_daily_sum += float(amt)
        target_rows.append(rr)
        daily_added_rows.append({"row": rr, "name": nm, "qty": qty, "spec": spec, "price": pr, "amount": round(float(amt), 2)})

    # recompute E1 total from our numeric cells + pristine source cached formula values
    total_daily_sum = 0.0
    for r in range(3, max(md_daily.max_row or 3, max(target_rows, default=0)) + 1):
        if not md_daily.cell(r, 2).value or not md_daily.cell(r, 3).value:
            continue
        v_new = md_daily.cell(r, 7).value
        if isinstance(v_new, (int, float)):
            total_daily_sum += float(v_new)
            continue
        cv = md_daily_v.cell(r, 7).value
        if isinstance(cv, (int, float)):
            total_daily_sum += float(cv)
        else:
            q_v, s_v, p_v = (md_daily.cell(r, cc).value for cc in (4, 5, 6))
            if all(isinstance(x, (int, float)) for x in (q_v, s_v, p_v)):
                total_daily_sum += float(q_v) * float(s_v) * float(p_v)
    md_daily["E1"].value = round(total_daily_sum, 2)

    # 2) 2026年材料明细 horizontal supplier block
    md_det = wb[S_MAT_DETAIL]
    md_det_v = wbv[S_MAT_DETAIL]
    md_det_src = wbf_src[S_MAT_DETAIL]
    bal_before = None
    bal_after = None
    det_row = None
    if mc:
        year_col, month_col, mat_col, pay_col, bal_col, note_col = mc - 2, mc - 1, mc, mc + 1, mc + 2, mc + 3
        # locate block total row via G2 formula references on column letter(mc)
        total_r = None
        m_g2 = re.search(rf"(?<![A-Z]){get_column_letter(mc)}\$?(\d+)", str(md_det_src["G2"].value or ""))
        if m_g2:
            total_r = int(m_g2.group(1))
        limit_r = (total_r - 1) if total_r else min(md_det.max_row or 300, 200)
        last_biz = 5
        for r in range(5, limit_r + 1):
            mv = md_det.cell(r, month_col).value
            if "合计" in str(mv or ""):
                continue
            has_val = any(
                md_det.cell(r, cc).value is not None and not (isinstance(md_det.cell(r, cc).value, str) and str(md_det.cell(r, cc).value).startswith("="))
                for cc in (month_col, mat_col, pay_col)
            )
            if has_val:
                last_biz = r
        # closed-form balance: opening balance at row 5 + sum(mat) - sum(pay) up to last_biz
        open_v = md_det_v.cell(5, bal_col).value
        open_v = float(open_v) if isinstance(open_v, (int, float)) else 0.0
        def _cv_num(r: int, c: int) -> float:
            v = md_det.cell(r, c).value
            if isinstance(v, (int, float)):
                return float(v)
            cv = md_det_v.cell(r, c).value
            return float(cv) if isinstance(cv, (int, float)) else 0.0

        acc_m = sum(_cv_num(r, mat_col) for r in range(6, last_biz + 1))
        acc_p = sum(_cv_num(r, pay_col) for r in range(6, last_biz + 1))
        prev_bal = round(open_v + acc_m - acc_p, 2)
        bal_before = round(prev_bal, 2)
        # choose first empty business row after last_biz (within limit_r)
        rr = last_biz + 1
        while rr <= limit_r and any(md_det.cell(rr, cc).value is not None and not str(md_det.cell(rr, cc).value).startswith("=") for cc in (month_col, mat_col, pay_col, note_col)):
            rr += 1
        det_row = rr
        mat_add = 0.0
        pay_add = 0.0
        row_note = note_append or ("材料入库" if kind == "inbound" else f"{payer or '材料'}付款")
        pay_also_total = float(draft.get("pay_also") or 0)
        detail_entries: list[tuple[float, float, str]] = []
        if kind == "inbound" and draft.get("items"):
            for idx_i, it in enumerate(draft["items"]):
                pa = pay_also_total if idx_i == 0 else 0.0
                detail_entries.append((float(it.get("amount") or 0), pa, (it.get("model") or "") + (" " + row_note if row_note else "")))
        elif kind == "inbound":
            detail_entries.append((float(draft.get("lump_amount") or 0), pay_also_total, row_note))
        else:
            detail_entries.append((0.0, float(draft.get("pay_amount") or 0), row_note))

        cur_bal = prev_bal
        det_rows_written = []
        for off, (m_amt, p_amt, n_txt) in enumerate(detail_entries):
            r_use = det_row + off
            while True:
                is_tot = ("合计" in str(md_det.cell(r_use, month_col).value or "") or (total_r is not None and r_use >= total_r))
                non_empty = any(
                    md_det.cell(r_use, cc).value is not None and not str(md_det.cell(r_use, cc).value).startswith("=")
                    for cc in (month_col, mat_col, pay_col)
                )
                if not is_tot and not non_empty:
                    break
                r_use += 1
            if total_r is not None and r_use >= total_r:
                # never write below/past total row; abort cleanly to keep ledger coherent
                raise RuntimeError(f"供应商「{sup}」在「{S_MAT_DETAIL}」的预留行空间不足（已到合计行第{total_r}行）")
            md_det.cell(r_use, year_col).value = d_obj.year if r_use == 5 or md_det.cell(r_use, year_col).value in (None, "") else md_det.cell(r_use, year_col).value
            md_det.cell(r_use, month_col).value = f"{d_obj.month}月{d_obj.day}日" if off > 0 else f"{d_obj.month}月"
            md_det.cell(r_use, mat_col).value = round(m_amt, 2) if m_amt else None
            md_det.cell(r_use, pay_col).value = round(p_amt, 2) if p_amt else None
            cur_bal = round(cur_bal + m_amt - p_amt, 2)
            md_det.cell(r_use, bal_col).value = cur_bal
            md_det.cell(r_use, note_col).value = n_txt[:80] if n_txt else None
            mat_add += m_amt
            pay_add += p_amt
            det_row = r_use
            det_rows_written.append({"row": r_use, "mat": m_amt, "pay": p_amt, "bal": cur_bal})

        # refresh block total cells referenced by G2 (mat sum) & J2 (pay sum) using python numeric sums over 5..limit_r
        sum_mat_all = 0.0
        sum_pay_all = 0.0
        for r in range(5, limit_r + 1):
            for col_t, acc in ((mat_col, "m"), (pay_col, "p")):
                v = md_det.cell(r, col_t).value
                if isinstance(v, (int, float)):
                    val = float(v)
                else:
                    cv = md_det_v.cell(r, col_t).value
                    val = float(cv) if isinstance(cv, (int, float)) else 0.0
                if col_t == mat_col:
                    sum_mat_all += val
                else:
                    sum_pay_all += val
        if total_r:
            # write numeric totals into the block's total row cells for mat_col/pay_col if those cells are formula or blank total positions
            tm = md_det.cell(total_r, mat_col)
            tp = md_det.cell(total_r, pay_col)
            if isinstance(tm.value, str) and tm.value.startswith("=") or tm.value is None:
                tm.value = round(sum_mat_all, 2)
            if isinstance(tp.value, str) and tp.value.startswith("=") or tp.value is None:
                tp.value = round(sum_pay_all, 2)
        # compute global G2/J2/M2/P2 across all blocks from cached + updated values
        all_mat_tot = 0.0
        all_pay_tot = 0.0
        all_bal_tot = 0.0
        mcol_list = [c for c in range(1, md_det.max_column + 1) if str(md_det.cell(4, c).value or "").strip() == "材料款"]
        m2_pairs = re.findall(r"\b([A-Z]{1,2})(\d+)\b", str(md_det_src["M2"].value or ""))
        m2_by_col = {column_index_from_string(a): int(b) for a, b in m2_pairs}
        g2_pairs = re.findall(r"\b([A-Z]{1,2})(\d+)\b", str(md_det_src["G2"].value or ""))
        g2_mat_by_col = {column_index_from_string(a): int(b) for a, b in g2_pairs}
        j2_pairs = re.findall(r"\b([A-Z]{1,2})(\d+)\b", str(md_det_src["J2"].value or ""))
        j2_pay_by_col = {column_index_from_string(a): int(b) for a, b in j2_pairs}
        for b_mc in mcol_list:
            if b_mc == mc:
                all_mat_tot += sum_mat_all
                all_pay_tot += sum_pay_all
                all_bal_tot += cur_bal
            else:
                cm = md_det_v.cell(g2_mat_by_col[b_mc], b_mc).value if b_mc in g2_mat_by_col else None
                cp = md_det_v.cell(j2_pay_by_col[b_mc], b_mc + 1).value if b_mc in j2_pay_by_col else None
                cb = md_det_v.cell(m2_by_col[b_mc + 2], b_mc + 2).value if (b_mc + 2) in m2_by_col else None
                all_mat_tot += float(cm) if isinstance(cm, (int, float)) else 0.0
                all_pay_tot += float(cp) if isinstance(cp, (int, float)) else 0.0
                all_bal_tot += float(cb) if isinstance(cb, (int, float)) else 0.0
        d2_v = wbv[S_MAT_DETAIL]["D2"].value
        d2_v = float(d2_v) if isinstance(d2_v, (int, float)) else 0.0
        md_det["G2"].value = round(all_mat_tot, 2)
        md_det["J2"].value = round(all_pay_tot, 2)
        md_det["M2"].value = round(all_bal_tot, 2)
        md_det["P2"].value = round(all_mat_tot + d2_v - all_pay_tot, 2)
        bal_after = cur_bal

    # 3) 2026年应付款 monthly payable top table (rows 4..20, header row 3)
    ap_ws = wb[S_MAT_PAYABLE]
    ap_v = wbv[S_MAT_PAYABLE]
    ap_row = None
    # find latest header row containing 客户名 (row 3)
    hdr_r = next((r for r in range(1, 10) if "客户" in str(ap_ws.cell(r, 1).value or "")), 3)
    for r in range(hdr_r + 1, hdr_r + 30):
        av = _clean_sup_name(ap_ws.cell(r, 1).value)
        if av and ("合计" in av):
            break
        if av:
            target_keys = {sup, _clean_sup_name(sup_name)}
            if ap_ws.cell(r, 1).value and (av in target_keys or any(len(k) >= 2 and k in av for k in target_keys) or _clean_sup_name(sup_name) in av or SUP_ALIAS.get(av) == sup):
                ap_row = r
                break
    month_note_added = ""
    ap_after = None
    if ap_row:
        m_pay_col = None
        max_m = 0
        for cc in range(2, 7):
            hv = str(ap_ws.cell(hdr_r, cc).value or "")
            mm = re.search(r"(\d{1,2})\s*月", hv)
            if mm:
                mnum = int(mm.group(1))
                max_m = max(max_m, mnum)
                if mnum == month:
                    m_pay_col = cc
        # totals columns: G(7) 小计, H(8) 已付款金额, I(9) 余款
        # G 小计若已被我们写过（数值）直接读它，以跨次保留未建月份列的累计；否则按 B..F 求和
        g_cur = ap_ws.cell(ap_row, 7).value
        if isinstance(g_cur, (int, float)):
            sum_small = float(g_cur)
        else:
            sum_small = sum(
                (float(ap_ws.cell(ap_row, cc).value) if isinstance(ap_ws.cell(ap_row, cc).value, (int, float)) else (float(ap_v.cell(ap_row, cc).value) if isinstance(ap_v.cell(ap_row, cc).value, (int, float)) else 0.0))
                for cc in range(2, 7)
            )
        paid_old = ap_ws.cell(ap_row, 8).value
        if not isinstance(paid_old, (int, float)):
            paid_old = ap_v.cell(ap_row, 8).value
        paid_old = float(paid_old) if isinstance(paid_old, (int, float)) else 0.0
        amt_in = 0.0
        pay_in = 0.0
        if kind == "inbound":
            amt_in = sum(float(it.get("amount") or 0) for it in draft.get("items") or []) if draft.get("items") else float(draft.get("lump_amount") or 0)
            pay_in = float(draft.get("pay_also") or 0)
        else:
            pay_in = float(draft.get("pay_amount") or 0)

        if m_pay_col:
            cur_m_val = ap_v.cell(ap_row, m_pay_col).value
            cur_m_val = float(cur_m_val) if isinstance(cur_m_val, (int, float)) else (float(ap_ws.cell(ap_row, m_pay_col).value) if isinstance(ap_ws.cell(ap_row, m_pay_col).value, (int, float)) else 0.0)
            ap_ws.cell(ap_row, m_pay_col).value = round(cur_m_val + amt_in, 2) if (amt_in or cur_m_val) else ap_ws.cell(ap_row, m_pay_col).value
            new_small = sum_small + amt_in
        else:
            # target month column does not exist (original table months only up to Sep): record in small total + note
            new_small = sum_small + amt_in
            if amt_in:
                month_note_added = f"原表月份列截至{max_m}月，{month}月新增应付 {round(amt_in, 2)} 元已并入小计并在备注注明"
                old_j = str(ap_ws.cell(ap_row, 10).value or "")
                tag = f"{month}月材料款{round(amt_in, 2):g}元"
                ap_ws.cell(ap_row, 10).value = (old_j + ("；" if old_j else "") + tag)[:120]
        ap_ws.cell(ap_row, 7).value = round(new_small, 2)
        ap_ws.cell(ap_row, 8).value = round(paid_old + pay_in, 2)
        ap_ws.cell(ap_row, 9).value = round(new_small - (paid_old + pay_in), 2)
        ap_after = {"row": ap_row, "small_total": round(new_small, 2), "paid": round(paid_old + pay_in, 2), "remain": round(new_small - (paid_old + pay_in), 2)}

    wb.save(dst)
    wb.close()
    wbv.close()
    wbf_src.close()

    # readback verification
    rb = load_workbook(dst, data_only=True)
    rb_daily_ok = True
    for dr in daily_added_rows:
        v = rb[S_MAT_DAILY].cell(dr["row"], 7).value
        if not isinstance(v, (int, float)) or abs(float(v) - dr["amount"]) >= 0.01:
            rb_daily_ok = False
    rb_bal_ok = True
    if mc and bal_after is not None:
        # find last written detail bal row (last non-empty in mat/pay after row 5)
        md_rb = rb[S_MAT_DETAIL]
        last_v = None
        for r in range(5, md_rb.max_row + 1):
            if md_rb.cell(r, mc + 2).value is not None and ("合计" not in str(md_rb.cell(r, mc - 1).value or "")):
                if md_rb.cell(r, mc).value is not None or md_rb.cell(r, mc + 1).value is not None or isinstance(md_rb.cell(r, mc - 1).value, str):
                    last_v = md_rb.cell(r, mc + 2).value
        if last_v is not None and abs(float(last_v) - bal_after) > 0.02:
            rb_bal_ok = False
    ap_rb_ok = True
    if ap_after:
        v = rb[S_MAT_PAYABLE].cell(ap_after["row"], 9).value
        if not isinstance(v, (int, float)) or abs(float(v) - ap_after["remain"]) >= 0.02:
            ap_rb_ok = False
    rb.close()
    src_untouched = store.sha256_file(src) == src_hash_before
    return {
        "ok": rb_daily_ok and rb_bal_ok and ap_rb_ok and src_untouched,
        "file": str(dst), "sheet_daily_rows": daily_added_rows, "detail_block_rows": det_row,
        "bal_before": bal_before, "bal_after": bal_after, "payable_after": ap_after,
        "month_note": month_note_added,
        "readback_verified": rb_daily_ok and rb_bal_ok and ap_rb_ok,
        "source_original_untouched": src_untouched,
    }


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
