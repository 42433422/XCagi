"""五星花材料应付台账的 Excel 读写与供应商匹配底层（由 materials_svc 编排调用）。"""

from __future__ import annotations


import datetime as dt

import re

from copy import copy

from pathlib import Path

from typing import Any


from openpyxl import load_workbook

from openpyxl.utils import column_index_from_string, get_column_letter

from openpyxl.utils.datetime import from_excel


from . import store


S_MAT_DAILY = "2026材料"


S_MAT_DETAIL = "2026年材料明细"


S_MAT_PAYABLE = "2026年应付款"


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

