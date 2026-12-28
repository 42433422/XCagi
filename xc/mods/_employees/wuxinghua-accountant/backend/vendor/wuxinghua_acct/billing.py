"""开送货单（套原模板）、确认入台账工作副本、回款登记、对账单生成。"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import re
import shutil
import uuid
from copy import copy, deepcopy
from pathlib import Path
from typing import Any

import docx
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

from . import ingest, outbox_svc, profiles, store


def _clean_name(name: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|]", "-", str(name or "").strip())
    return s[:120]


def _to_int_if_int(v: float) -> int | float:
    return int(v) if float(v).is_integer() else round(float(v), 4)


def next_order_no(user_id: int, wb, order_date: str) -> str:
    d = order_date.replace("-", "")
    seq = 1
    existing = set()
    ws_rows = wb[ingest.find_dn_sheet(wb)].iter_rows(min_row=1, max_row=4, values_only=True) if ingest.find_dn_sheet(wb) in wb.sheetnames else []
    for row in ws_rows:
        for v in row:
            if isinstance(v, str) and "订单编号" in v:
                m = re.search(r"订单编号[：:]\s*(\S+)", v)
                if m:
                    existing.add(m.group(1).strip())
    conn = store.connect(user_id)
    try:
        for r in conn.execute("SELECT order_no FROM orders").fetchall():
            existing.add(r["order_no"])
    finally:
        conn.close()
    while True:
        cand = f"{d}-{seq:03d}"
        if cand not in existing:
            return cand
        seq += 1


def _mode_spec(user_id: int, unit: str, model: str) -> float | None:
    return profiles.spec_info(user_id, unit, model)[0]


def resolve_items(user_id: int, unit: str, raw_items: list[dict[str, Any]]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for raw in raw_items or []:
        model_disp = re.sub(r"\s+", "", str(raw.get("model") or "")).replace("：", ":")
        model_key = profiles.model_match_key(model_disp)
        name = str(raw.get("name") or "").strip()
        qty_in = raw.get("qty")
        qty = float(qty_in) if qty_in is not None and qty_in != "" else None
        spec = raw.get("spec")
        spec_given = spec is not None and spec != ""
        spec_f = float(spec) if spec_given else None
        spec_src = "用户指定规格" if spec_given else ""
        kg_in = raw.get("kg")
        kg_f = float(kg_in) if kg_in is not None and kg_in != "" else None
        unit_name = str(raw.get("unit_name") or "件")
        price_in = raw.get("price")
        price_val = None
        price_src = ""
        src_ref = ""
        lk: dict[str, Any] = {}
        rec_spec = None
        if price_in is not None and price_in != "":
            price_val = float(price_in)
            price_src = "用户指定单价"
            src_ref = "对话中指定单价"
            lk0 = ingest.lookup_price(user_id, unit, model=model_key or model_disp)
            if lk0.get("found"):
                rec0 = lk0["record"]
                if not name:
                    name = rec0.get("name") or ""
                rec_spec = rec0.get("specification")
        else:
            lk = ingest.lookup_price(user_id, unit, model=model_key or model_disp, name=name, spec=spec_f)
            if not lk.get("found") and model_disp != (model_key or ""):
                lk = ingest.lookup_price(user_id, unit, model=model_disp, name=name, spec=spec_f)
            if lk.get("found"):
                rec = lk["record"]
                price_val = float(rec["price"])
                price_src = "报价表" if rec["basis"] == "quote" else "历史成交"
                src_ref = f"{rec['source_file']}[{rec['source_sheet']}]行{rec['source_row']}"
                if not name:
                    name = rec["name"]
                rec_spec = rec.get("specification")

        if spec_f is None and kg_f is not None and qty:
            spec_f = round(kg_f / qty, 4)
            spec_src = "按总KG÷桶数换算"
        if spec_f is None:
            msp, msrc = profiles.spec_info(user_id, unit, model_key or model_disp)
            if msp:
                spec_f, spec_src = msp, msrc
        if spec_f is None and rec_spec:
            spec_f = float(rec_spec)
            spec_src = "报价/成交记录规格"
        if qty is None and kg_f is not None and spec_f:
            qty = round(kg_f / spec_f, 4)
        if qty is None:
            qty = 1.0
        if qty == 0:
            continue
        if spec_f is not None:
            kg_use = store.d2(qty * spec_f)
        elif kg_f is not None:
            kg_use = store.d2(kg_f)
        else:
            kg_use = None
        if kg_use is None:
            missing.append({"model": model_disp, "name": name, "reason": "缺规格/KG，无法计算总重"})
            continue
        if price_val is None:
            missing.append({"model": model_disp, "name": name, "reason": "未查到报价或成交价", "candidates": lk.get("candidates", []) if not price_in else []})
            continue
        amount = store.d2(kg_use * price_val)
        items.append({
            "model": model_disp, "match_model": model_key, "name": name, "qty": qty, "spec": spec_f, "kg": kg_use,
            "price": price_val, "amount": amount, "note": str(raw.get("note") or "").strip(), "unit_name": unit_name,
            "spec_source": spec_src, "price_source": price_src, "price_ref": src_ref,
        })
    return {"ok": not missing, "items": items, "missing": missing}


def _shift_merged_and_insert(ws, insert_before_row: int, count: int) -> None:
    to_shift = [str(rng) for rng in list(ws.merged_cells.ranges) if rng.min_row >= insert_before_row]
    for rng in to_shift:
        ws.unmerge_cells(rng)
    ws.insert_rows(insert_before_row, count)
    from openpyxl.worksheet.cell_range import CellRange

    for rng in to_shift:
        cr = CellRange(rng)
        cr.shift(row_shift=count)
        ws.merge_cells(str(cr))


def render_delivery_note(
    user_id: int,
    src_path: str,
    dn_sheet: str,
    unit_buyer: str,
    contact_person: str,
    order_no: str,
    order_date: str,
    items: list[dict[str, Any]],
    out_path: Path,
    sales_owner: str | None = None,
) -> dict[str, Any]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, out_path)
    wb = load_workbook(out_path)
    ws = wb[dn_sheet]

    # header row and column mapping from template header labels
    hr = 3
    for r in range(1, 10):
        if any(v and "型号" in re.sub(r"\s+", "", str(v)) for v in (ws.cell(r, c).value for c in range(1, 13))):
            hr = r
            break
    cols: dict[str, int] = {}
    for c in range(1, 16):
        t = re.sub(r"\s+", "", str(ws.cell(hr, c).value or ""))
        tl = t.lower()
        if not t:
            continue
        if "型号" in t and "model" not in cols:
            cols["model"] = c
        elif "名称" in t and "name" not in cols:
            cols["name"] = c
        elif "规格" in t and "spec" not in cols:
            cols["spec"] = c
        elif "单价" in t and "price" not in cols:
            cols["price"] = c
        elif "金额" in t and "amt" not in cols:
            cols["amt"] = c
        elif "备" in t and "注" in t and "note" not in cols:
            cols["note"] = c
        elif "数量" in t and ("件" in t or "桶" in t) and "qty" not in cols:
            cols["qty"] = c
        elif ("数量" in t and "kg" in tl) and "kg" not in cols:
            cols["kg"] = c
    for req in ("model", "name", "qty", "spec", "price", "amt"):
        if req not in cols:
            return {"ok": False, "error": f"模板 {dn_sheet} 表头未识别到列：{req}"}
    if "kg" not in cols:
        cols["kg"] = cols["spec"] + 1

    # sum rows & item range from template formulas
    sum_qty_row = None
    item_start, item_end = hr + 1, hr + 10
    for r in range(hr + 1, ws.max_row + 1):
        fv = ws.cell(r, cols["qty"]).value
        if isinstance(fv, str) and "SUM(" in fv.upper():
            sum_qty_row = r
            m = re.search(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", fv)
            if m:
                item_start, item_end = int(m.group(2)), int(m.group(4))
            else:
                item_end = r - 1
            break
    if sum_qty_row is None:
        sum_qty_row = item_end + 1
    # Bound label/total lookup near this sheet's first 合计 row: some workbooks stack a second
    # delivery-note template below row 27 (e.g. 侯雪梅 rows 27..44); never cross into it.
    lbl_row = next(
        (
            r for r in range(sum_qty_row, min(ws.max_row or 0, sum_qty_row + 3) + 1)
            if "大" in str(ws.cell(r, 1).value or "") and "写" in str(ws.cell(r, 1).value or "")
        ),
        None,
    )
    total_row = lbl_row or sum_qty_row

    n_items = len(items)
    capacity = item_end - item_start + 1
    if n_items > capacity:
        extra = n_items - capacity
        _shift_merged_and_insert(ws, sum_qty_row, extra)
        # copy style & merge for new item rows
        for rr in range(item_end + 1, item_end + 1 + extra):
            for c in range(1, 14):
                src_cell = ws.cell(item_start, c)
                dst = ws.cell(rr, c)
                dst._style = copy(src_cell._style)
            ws.row_dimensions[rr].height = ws.row_dimensions[item_start].height
            # merge model..name-1 if template did
            if cols["name"] - 1 >= cols["model"]:
                ws.merge_cells(start_row=rr, start_column=cols["model"], end_row=rr, end_column=cols["name"] - 1)
        item_end += extra
        sum_qty_row += extra
        total_row += extra
        lbl_row = (lbl_row + extra) if lbl_row else None

    # clear item rows
    clear_cols = {cols[k] for k in ("model", "name", "qty", "spec", "kg", "price", "amt", "note") if k in cols}
    for r in range(item_start, item_end + 1):
        for c in clear_cols:
            ws.cell(r, c).value = None
        # ensure model..name-1 merged (if originally merged at r)
        # leave existing merges intact

    total_qty = store.d2(sum(i["qty"] for i in items))
    total_kg = store.d2(sum(i["kg"] for i in items))
    total_amt = store.d2(sum(i["amount"] for i in items))

    for idx, it in enumerate(items):
        r = item_start + idx
        ws.cell(r, cols["model"]).value = it["model"] or None
        ws.cell(r, cols["name"]).value = it["name"] or None
        ws.cell(r, cols["qty"]).value = _to_int_if_int(float(it["qty"]))
        ws.cell(r, cols["spec"]).value = _to_int_if_int(float(it["spec"])) if it.get("spec") is not None else None
        ws.cell(r, cols["kg"]).value = _to_int_if_int(float(it["kg"]))
        ws.cell(r, cols["price"]).value = it["price"]
        ws.cell(r, cols["amt"]).value = it["amount"]
        if "note" in cols:
            ws.cell(r, cols["note"]).value = it.get("note") or None

    ws.cell(sum_qty_row, cols["qty"]).value = _to_int_if_int(float(total_qty))
    ws.cell(total_row, cols["amt"]).value = total_amt
    if lbl_row:
        ws.cell(lbl_row, cols["name"]).value = store.rmb_upper(total_amt)
    elif cols["amt"] - 1 > 0:
        ws.cell(total_row, cols["name"]).value = store.rmb_upper(total_amt)

    # update A2 meta line preserving template labels/spacing (supports both 日期：... and bare YYYY年MM月DD日)
    a2_orig = str(ws.cell(2, 1).value or "")
    try:
        dt_obj = dt.date.fromisoformat(order_date)
        date_cn = f"{dt_obj.year}年{dt_obj.month:02d}月{dt_obj.day:02d}日"
    except ValueError:
        date_cn = order_date
    s = a2_orig
    if re.search(r"日期\s*[:：]", s):
        s = re.sub(r"(日期\s*[:：]\s*)(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}[-./]\d{1,2}[-./]\d{1,2}|\S+)", lambda m: m.group(1) + date_cn, s, count=1)
    elif re.search(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", s):
        s = re.sub(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", date_cn, s, count=1)
    elif re.search(r"订单编号", s):
        s = re.sub(r"(\s*订单编号)", f"   日期：{date_cn}\\1", s, count=1)
    else:
        s = (s.rstrip() + f"   日期：{date_cn}")
    if re.search(r"订单编号\s*[:：]", s):
        s = re.sub(r"(订单编号\s*[:：]\s*)\S+", lambda m: m.group(1) + order_no, s, count=1)
    else:
        s = (s.rstrip() + f"   订单编号：{order_no}")
    if contact_person and re.search(r"联系人\s*[:：]", s):
        s = re.sub(r"(联系人\s*[:：]\s*)[^\s]+", lambda m: m.group(1) + contact_person, s, count=1)
    if unit_buyer:
        if re.search(r"购货单位(?:[（(]乙方[)）])?\s*[:：]", s):
            s = re.sub(r"(购货单位(?:[（(]乙方[)）])?\s*[:：]\s*)[^\s]+", lambda m: m.group(1) + unit_buyer, s, count=1)
        else:
            s = f"购货单位：{unit_buyer}   {s}"
    ws.cell(2, 1).value = s

    owner_written = None
    if sales_owner:
        for rr in range((lbl_row or total_row) + 1, min(ws.max_row or 0, (lbl_row or total_row) + 10) + 1):
            av = str(ws.cell(rr, 1).value or "")
            if "销售负责人" in av:
                ws.cell(rr, 1).value = re.sub(r"(销售负责人\s*[:：]\s*)[^\s]+", lambda m: m.group(1) + sales_owner, av, count=1)
                owner_written = av
                break

    wb.save(out_path)
    wb.close()

    # read-back verification (data_only=True -> numeric values we wrote)
    chk = load_workbook(out_path, data_only=True)
    cws = chk[dn_sheet]
    rb_ok = True
    rb_rows = []
    for idx, it in enumerate(items):
        r = item_start + idx
        a_got = float(cws.cell(r, cols["amt"]).value or 0)
        kg_got = float(cws.cell(r, cols["kg"]).value or 0)
        p_got = float(cws.cell(r, cols["price"]).value or 0)
        ok_row = abs(a_got - it["amount"]) < 0.01 and abs(kg_got - it["kg"]) < 0.02 and abs(p_got - it["price"]) < 0.0001
        rb_ok = rb_ok and ok_row
        rb_rows.append({"row": r, "ok": ok_row})
    total_rb = float(cws.cell(total_row, cols["amt"]).value or 0)
    rb_ok = rb_ok and abs(total_rb - total_amt) < 0.01
    chk.close()
    return {
        "ok": True, "file": str(out_path), "sheet": dn_sheet,
        "item_start": item_start, "item_rows": [item_start + i for i in range(n_items)],
        "sum_qty_row": sum_qty_row, "lbl_row": lbl_row, "total_row": total_row,
        "total_qty": total_qty, "total_kg": total_kg, "total_amount": total_amt,
        "a2": s, "owner_line": owner_written, "readback_verified": rb_ok, "readback_rows": rb_rows, "rmb_upper": store.rmb_upper(total_amt),
    }


def _append_to_ledger_copy(user_id: int, src_path: str, unit: str, order_no: str, order_date: str, items: list[dict[str, Any]], ledger_tag: str | None = None) -> dict[str, Any]:
    src = Path(src_path)
    src_hash_before = store.sha256_file(src)
    ldir = store.data_root(user_id) / "ledger_copies"
    ldir.mkdir(parents=True, exist_ok=True)
    lc_path = ldir / src.name
    if not lc_path.exists():
        shutil.copy2(src, lc_path)

    # openpyxl clears formula <v> caches when saving the copy, so chain columns/last original row must be located from the pristine src
    wb_v = load_workbook(src, data_only=True)
    target_sn = None
    best_score = -1
    cols_info = None
    yr = order_date[:4] if order_date else "2026"
    y2 = yr[2:]
    dn = ingest.find_dn_sheet(wb_v)
    for sn in wb_v.sheetnames:
        if any(k in sn for k in ("回款", "报价", "成本", "材料", "尾数", "欠款", "登记")):
            continue
        if sn == dn:
            continue
        ws_v = wb_v[sn]
        rows = ingest.read_rows(wb_v, sn, max_row=min(ws_v.max_row or 0, 2500))
        ci = ingest.find_chain_columns(rows)
        if not ci.get("ok"):
            continue
        hits = sum(1 for row in rows if ci["chain_ok"](row))
        yr_match = (yr in sn or f"{y2}年" in sn or sn.startswith(y2))
        score = hits + (100000 if yr_match else 0)
        if score > best_score:
            best_score, target_sn, cols_info = score, sn, (ci, rows)
    if target_sn is None or cols_info is None:
        wb_v.close()
        return {"ok": False, "error": f"台账副本中未找到可识别的年度出货明细表（src={src.name}）"}
    ci, rows = cols_info
    wb_v.close()

    wb = load_workbook(lc_path)
    ws = wb[target_sn]
    last_idx = max((idx for idx in range(len(rows)) if ci["chain_ok"](rows[idx]) and not any("合计" in str(x) for x in rows[idx][:5] if isinstance(x, str))), default=(ci["header_row"] or 0))
    src_last_excel_row = last_idx + 1
    template_styles = {c: copy(ws.cell(src_last_excel_row, c)._style) for c in range(1, 18)}
    row_height = ws.row_dimensions[src_last_excel_row].height
    factory_tag = ws.cell(src_last_excel_row, 1).value if ci["date"] > 0 and ws.cell(src_last_excel_row, 1).value and not str(ws.cell(src_last_excel_row, 1).value).startswith("=SUM") else None
    last_excel_row = src_last_excel_row
    c_ono_chk = ci["order_no"] + 1
    c_mdl_chk = ci["model"] + 1
    while last_excel_row + 1 <= (ws.max_row or 0):
        nr = last_excel_row + 1
        if ws.cell(nr, c_ono_chk).value is not None and ws.cell(nr, c_mdl_chk).value is not None:
            last_excel_row = nr
        else:
            break

    insert_at = last_excel_row + 1
    if insert_at <= (ws.max_row or 0):
        _shift_merged_and_insert(ws, insert_at, len(items))
        # fix SUM ranges below inserted block so totals include new items
        for r_after in range(insert_at + len(items), ws.max_row + 1):
            for c in range(1, 16):
                fv = ws.cell(r_after, c).value
                if isinstance(fv, str) and fv.startswith("=SUM("):
                    def bump(m):
                        col_s, r1, col_e, r2 = m.group(1), int(m.group(2)), m.group(3), int(m.group(4))
                        if r2 >= insert_at:
                            r2 += len(items)
                        if r1 > insert_at:
                            r1 += len(items)
                        return f"{col_s}{r1}:{col_e}{r2}"
                    ws.cell(r_after, c).value = re.sub(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", bump, fv)

    c_date, c_ono, c_model, c_name = ci["date"] + 1, ci["order_no"] + 1, ci["model"] + 1, ci["name"] + 1
    c_q, c_s, c_k, c_p, c_a = (ci[k] + 1 for k in ("q", "s", "k", "p", "a"))
    c_note = c_a + 1
    start_row = insert_at
    try:
        d_obj = dt.date.fromisoformat(order_date)
    except ValueError:
        d_obj = dt.date.today()

    for i, it in enumerate(items):
        r = insert_at + i
        for c, stl in template_styles.items():
            ws.cell(r, c)._style = stl
        if row_height:
            ws.row_dimensions[r].height = row_height
        tag_use = ledger_tag or factory_tag
        if tag_use is not None and ci["date"] > 0:
            ws.cell(r, 1).value = tag_use
        ws.cell(r, c_date).value = d_obj
        ws.cell(r, c_ono).value = order_no
        ws.cell(r, c_model).value = it["model"] or None
        ws.cell(r, c_name).value = it["name"] or None
        ws.cell(r, c_q).value = _to_int_if_int(float(it["qty"]))
        ws.cell(r, c_s).value = _to_int_if_int(float(it["spec"])) if it.get("spec") is not None else None
        ws.cell(r, c_k).value = _to_int_if_int(float(it["kg"]))
        ws.cell(r, c_p).value = it["price"]
        ws.cell(r, c_a).value = it["amount"]
        if it.get("note"):
            ws.cell(r, c_note).value = str(it["note"])[:120]

    wb.save(lc_path)
    wb.close()
    src_hash_after = store.sha256_file(src)

    # read back ledger copy
    chk = load_workbook(lc_path, data_only=True)
    cws = chk[target_sn]
    rb_ok = all(abs(float(cws.cell(insert_at + i, c_a).value or 0) - it["amount"]) < 0.01 for i, it in enumerate(items))
    chk.close()
    return {
        "ok": True, "file": str(lc_path), "sheet": target_sn,
        "rows": [insert_at + i for i in range(len(items))],
        "readback_verified": rb_ok,
        "source_original_untouched": src_hash_before == src_hash_after,
    }


def create_delivery(
    user_id: int,
    source_dir: str,
    unit_query: str,
    raw_items: list[dict[str, Any]],
    order_no: str | None = None,
    order_date: str | None = None,
    contact_person: str | None = None,
    confirm: bool = False,
    request_id: str | None = None,
    to_target: str | None = None,
    allow_draft_partial: bool = False,
    buyer_override: str | None = None,
    sales_owner: str | None = None,
    order_mode: str = "legacy",
) -> dict[str, Any]:
    am = profiles.alias_meta(user_id, unit_query)
    hint = profiles.workbook_hint(user_id, unit_query)
    found = ingest.find_unit_workbook(source_dir, hint or unit_query)
    if not found.get("ok") and hint != unit_query:
        found = ingest.find_unit_workbook(source_dir, unit_query)
    if not found.get("ok"):
        return found
    unit = found["stem"]
    rid = request_id or uuid.uuid4().hex[:20]
    order_date = order_date or dt.date.today().isoformat()

    conn = store.connect(user_id)
    try:
        existing = conn.execute("SELECT * FROM orders WHERE request_id=?", (rid,)).fetchone()
        if existing and existing["status"] == "confirmed":
            return {
                "ok": True, "already_confirmed": True, "idempotent": True, "order_no": existing["order_no"],
                "unit": existing["unit"], "status": "confirmed", "dn_file": existing["dn_file"],
                "ledger_file": existing["ledger_file"], "ledger_sheet": existing["ledger_sheet"],
                "ledger_rows": json.loads(existing["ledger_rows"] or "[]"), "total_amount": existing["total_amount"],
                "message": "该请求此前已确认入账，已幂等返回原结果，未重复写入台账。",
            }
    finally:
        conn.close()

    res = resolve_items(user_id, unit, raw_items)
    items = res["items"]
    if not items or (res["missing"] and not (allow_draft_partial and allow_draft_partial)):
        if not items:
            return {"ok": False, "error": "没有可开具的有效明细行（缺单价或规格时不编造）", "missing": res["missing"], "unit": unit}

    wb = load_workbook(found["path"], data_only=True)
    dn_sheet = found["dn_sheet"]
    if not dn_sheet:
        wb.close()
        return {"ok": False, "error": f"{unit}工作簿中未找到送货单模板 sheet"}
    buyer_tpl, contact_tpl = ingest.parse_buyer_info(wb, dn_sheet)
    buyer_name = buyer_override or am.get("buyer") or buyer_tpl or unit
    contact_use = profiles.resolve_contact(user_id, unit, contact_person, contact_tpl)
    owner_use = sales_owner or (store.get_kv(user_id, f"sales_owner:{dn_sheet}", "") or None)
    if existing:
        order_no = existing["order_no"]
    elif not order_no:
        order_no = profiles.alloc_order_no(user_id, source_dir, order_date) if order_mode == "video" else next_order_no(user_id, wb, order_date)
    elif order_mode == "video":
        profiles.alloc_order_no(user_id, source_dir, order_date, explicit=order_no)
    wb.close()

    order_no = str(order_no).strip()
    # uniqueness check on confirmed orders (re-rendering a draft keeps its order_no & replaces its row)
    conn = store.connect(user_id)
    try:
        dup = conn.execute("SELECT request_id, unit, status FROM orders WHERE order_no=? AND status='confirmed'", (order_no,)).fetchone()
        if dup and dup["request_id"] != rid:
            conn.close()
            return {"ok": False, "error": f"订单编号「{order_no}」已在「{dup['unit']}」确认入账，禁止重复单号重复记账。", "duplicate_order_no": True}
    finally:
        conn.close()
    profiles.alloc_order_no(user_id, source_dir, order_date, explicit=order_no)

    out_dir = store.data_root(user_id) / "deliveries"
    out_path = out_dir / f"{_clean_name(unit)}_送货单_{_clean_name(order_no)}.xlsx"
    render = render_delivery_note(user_id, found["path"], dn_sheet, buyer_name, contact_use, order_no, order_date, items, out_path, sales_owner=owner_use)
    if not render.get("ok"):
        return render
    ledger_tag_use = am.get("ledger_tag") or ""
    store.set_kv(user_id, f"order_meta:{order_no}", {"ledger_tag": ledger_tag_use, "buyer": buyer_name, "contact": contact_use, "source_path": found["path"]})

    status = "confirmed" if confirm else "draft"
    ledger_res: dict[str, Any] = {}
    with store.closing_connect(user_id) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO orders(order_no,request_id,unit,contact_person,order_date,items_json,total_qty,total_kg,total_amount,status,dn_file,created_at,confirmed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_no, rid, unit, contact_use, order_date, json.dumps(items, ensure_ascii=False),
                render["total_qty"], render["total_kg"], render["total_amount"], status, str(out_path), store.now(), store.now() if confirm else 0.0,
            ),
        )
    if confirm:
        ledger_res = _append_to_ledger_copy(user_id, found["path"], unit, order_no, order_date, items, ledger_tag=ledger_tag_use or None)
        if not ledger_res.get("ok"):
            return {"ok": False, "error": "送货单已生成，但写入台账副本失败：" + str(ledger_res.get("error")), "dn_file": str(out_path)}
        with store.closing_connect(user_id) as conn:
            for i, it in enumerate(items):
                conn.execute(
                    "INSERT OR IGNORE INTO entries(entry_key,unit,kind,biz_date,order_no,model,name,qty,spec,kg,price,amount,method,note,target_sheet,target_row,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"ord:{order_no}:{i}", unit, "sale", order_date, order_no, it["model"], it["name"],
                        it["qty"], it["spec"], it["kg"], it["price"], it["amount"], "", it["note"],
                        ledger_res["sheet"], ledger_res["rows"][i], store.now(),
                    ),
                )
            conn.execute(
                "UPDATE orders SET ledger_file=?, ledger_sheet=?, ledger_rows=?, confirmed_at=? WHERE order_no=?",
                (ledger_res["file"], ledger_res["sheet"], json.dumps(ledger_res["rows"]), store.now(), order_no),
            )
        store.set_kv(user_id, f"last_order:{unit}", order_no)

    queued = None
    desktop_file = ""
    if to_target and confirm:
        text = (
            f"{buyer_name or unit}您好，送货单 {order_no}（{order_date}）已开好，"
            f"共 {render['total_qty']:g} 件、{store.fmt_money(render['total_kg'])} KG，金额 {store.fmt_money(render['total_amount'])} 元"
            f"（大写：{render['rmb_upper']}），请查收附件核对。"
        )
        queued = outbox_svc.enqueue(user_id, to_target, text, [str(out_path)], source="wuxinghua_delivery")
        if queued and queued.get("blocked"):
            try:
                desktop_file = str(store.copy_to_desktop(out_path, prefix="送货单_"))
            except OSError:
                desktop_file = ""

    return {
        "ok": True, "order_no": order_no, "request_id": rid, "unit": unit, "buyer": buyer_name,
        "contact_person": contact_use, "sales_owner_line": render.get("owner_line"),
        "order_date": order_date, "status": status, "dn_file": str(out_path), "sheet_used": dn_sheet,
        "items": items, "total_qty": render["total_qty"], "total_kg": render["total_kg"],
        "total_amount": render["total_amount"], "rmb_upper": render["rmb_upper"],
        "dn_readback_verified": render["readback_verified"], "ledger": ledger_res, "queued": queued,
        "desktop_file": desktop_file,
    }


def confirm_order(user_id: int, source_dir: str, unit_query: str, order_no: str | None = None) -> dict[str, Any]:
    conn = store.connect(user_id)
    try:
        if order_no:
            row = conn.execute("SELECT * FROM orders WHERE unit=? AND order_no=? ORDER BY created_at DESC LIMIT 1", (unit_query, order_no)).fetchone()
            if not row:
                # allow across all units
                row = conn.execute("SELECT * FROM orders WHERE order_no=? ORDER BY created_at DESC LIMIT 1", (order_no,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM orders WHERE status='draft' ORDER BY created_at DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    if not row:
        return {"ok": False, "error": "没有找到可确认的送货单草稿。"}
    if row["status"] == "confirmed":
        return {"ok": True, "already_confirmed": True, "order_no": row["order_no"], "ledger_file": row["ledger_file"], "ledger_rows": json.loads(row["ledger_rows"] or "[]"), "message": "该单已入账，未重复写入。"}
    items = json.loads(row["items_json"])
    unit_stem = row["unit"]
    wb_unit = ingest.find_unit_workbook(source_dir, unit_stem)
    if not wb_unit.get("ok"):
        return {"ok": False, "error": wb_unit.get("error")}
    found_path = wb_unit["path"]
    om = store.get_kv(user_id, f"order_meta:{row['order_no']}", {}) or {}
    ledger_res = _append_to_ledger_copy(user_id, found_path, row["unit"], row["order_no"], row["order_date"], items, ledger_tag=om.get("ledger_tag") or None)
    if not ledger_res.get("ok"):
        return ledger_res
    with store.closing_connect(user_id) as conn:
        for i, it in enumerate(items):
            conn.execute(
                "INSERT OR IGNORE INTO entries(entry_key,unit,kind,biz_date,order_no,model,name,qty,spec,kg,price,amount,method,note,target_sheet,target_row,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"ord:{row['order_no']}:{i}", row["unit"], "sale", row["order_date"], row["order_no"], it["model"], it["name"],
                    it["qty"], it["spec"], it["kg"], it["price"], it["amount"], "", it["note"],
                    ledger_res["sheet"], ledger_res["rows"][i], store.now(),
                ),
            )
        conn.execute(
            "UPDATE orders SET status='confirmed', ledger_file=?, ledger_sheet=?, ledger_rows=?, confirmed_at=? WHERE order_no=? AND request_id=?",
            (ledger_res["file"], ledger_res["sheet"], json.dumps(ledger_res["rows"]), store.now(), row["order_no"], row["request_id"]),
        )
    return {
        "ok": True, "order_no": row["order_no"], "unit": row["unit"], "total_amount": row["total_amount"],
        "dn_file": row["dn_file"], "ledger": ledger_res,
    }


def record_payment(user_id: int, unit: str, amount: float, pay_date: str | None = None, method: str = "微信/银行", note: str = "") -> dict[str, Any]:
    if amount is None or float(amount) == 0:
        return {"ok": False, "error": "收款金额不能为 0"}
    pay_date = pay_date or dt.date.today().isoformat()
    ekey = "pay:" + uuid.uuid4().hex[:16]
    amt = store.d2(abs(float(amount)))
    with store.closing_connect(user_id) as conn:
        conn.execute(
            "INSERT INTO entries(entry_key,unit,kind,biz_date,order_no,amount,method,note,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (ekey, unit, "payment", pay_date, "", amt, method, note, store.now()),
        )
    # append to a dedicated clean payment register workbook (never corrupt custom sheets)
    reg = store.data_root(user_id) / "ledger_copies" / "AI收款登记表.xlsx"
    if reg.exists():
        wb = load_workbook(reg)
        ws = wb.active
    else:
        wb = Workbook()
        ws = wb.active
        ws.title = "收款登记"
        ws.append(["日期", "客户/购买单位", "收款金额/元", "收款方式", "备注", "登记时间"])
        for c in range(1, 7):
            ws.cell(1, c).font = Font(bold=True)
    ws.append([pay_date, unit, amt, method, note, dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    reg.parent.mkdir(parents=True, exist_ok=True)
    wb.save(reg)
    wb.close()
    return {"ok": True, "entry_key": ekey, "unit": unit, "amount": amt, "biz_date": pay_date, "method": method, "register_file": str(reg)}


from .statement_gen import make_statement  # noqa: E402,F401
