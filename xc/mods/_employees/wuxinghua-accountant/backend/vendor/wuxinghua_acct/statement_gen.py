"""客户对账单生成（Word 克隆客户历史对账单版式 + 配套 Excel + 回读校验，绝不修改原件）。"""

from __future__ import annotations

import datetime as dt
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

import docx
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from . import ingest, reconcile, store


def _clean_name(name: str) -> str:
    return "".join(ch for ch in str(name or "") if ch not in '\\/:*?"<>|').strip() or "客户"


def _set_docx_row_cells(row, values: list[str]) -> None:
    seen = set()
    idx = 0
    for cell in row.cells:
        tc_id = id(cell._tc)
        if tc_id in seen:
            continue
        seen.add(tc_id)
        if idx < len(values):
            cell.text = values[idx]
        idx += 1


def make_statement(user_id: int, source_dir: str, unit_query: str, period_end: str | None = None, opening_balance: float | None = None, opening_note: str = "") -> dict[str, Any]:
    stmts = []
    from . import reconcile

    stmts = reconcile.match_statements(reconcile.load_statements(user_id, source_dir), unit_query)
    # historical opening balance: latest cached statement with cutoff before period_end (or explicit opening)
    period_end = period_end or dt.date.today().isoformat()
    pe = dt.date.fromisoformat(period_end)

    prior = [s for s in stmts if s.get("cutoff_date") and s["cutoff_date"] < period_end and not s["is_copy"]]
    if not prior:
        prior = [s for s in stmts if s.get("cutoff_date") and s["cutoff_date"] < period_end]
    open_bal = float(opening_balance) if opening_balance is not None else 0.0
    open_from = opening_note or "手动指定"
    if opening_balance is None and prior:
        prior.sort(key=lambda s: s["cutoff_date"], reverse=True)
        chosen = prior[0]
        f_prior = reconcile.facts(chosen)
        if f_prior["total_bal"] is not None:
            open_bal = float(f_prior["total_bal"])
            open_from = f"承上：{chosen['filename']}（{f_prior['cutoff_text']} 期末欠款 {store.fmt_money(open_bal)} 元）"

    # confirmed entries in (open_window, period_end]: use entries from DB for current period
    # find entries strictly after latest prior cutoff if used, else all confirmed entries up to period_end (excluding double-counting historical imported)
    cutoff_bound = max((s["cutoff_date"] for s in prior), default="") if opening_balance is None and prior else ""
    conn = store.connect(user_id)
    try:
        rows = conn.execute(
            "SELECT * FROM entries WHERE unit LIKE ? AND biz_date<=? ORDER BY biz_date ASC, created_at ASC",
            (f"%{unit_query[:2]}%", period_end),
        ).fetchall()
        # filter exact unit better
        rows = [r for r in rows if unit_query[:2] in r["unit"] or r["unit"] in unit_query]
        if cutoff_bound:
            rows = [r for r in rows if r["biz_date"] > cutoff_bound]
    finally:
        conn.close()

    # exact historical statement reproduction when target period already has a real statement and no newer confirmed entries exist
    exact = [s for s in stmts if s.get("cutoff_date") == period_end and not s["is_copy"] and "内部" not in s["filename"]]
    if exact and opening_balance is None:
        ex = exact[0]
        fe = reconcile.facts(ex)
        later_cnt = sum(1 for r in rows if r["biz_date"] > period_end)
        if not rows or later_cnt == 0:
            ex_rows = [r for r in ex["rows"] if not r["is_total"] and r["label"].strip() != "合计"]
            body_rows = []
            run_b = 0.0
            for r in ex_rows:
                if r["debit"] is not None:
                    run_b = store.d2(run_b + r["debit"])
                if r["credit"] is not None:
                    run_b = store.d2(run_b - r["credit"])
                bal_v = r["balance"] if r["balance"] is not None else run_b
                body_rows.append([
                    r["label"],
                    store.fmt_money(r["debit"]) if r["debit"] is not None else "",
                    store.fmt_money(r["credit"]) if r["credit"] is not None else "",
                    store.fmt_money(bal_v),
                ])
            tot_r = fe["total_row"]
            running = store.d2(fe["total_bal"] if fe["total_bal"] is not None else run_b)
            total_debit = store.d2(fe["total_debit"] or run_b)
            total_credit = store.d2(fe["total_credit"] if fe["total_credit"] is not None else fe["receipt_sum"])
            total_row_vals = [
                (tot_r["label"] if tot_r else f"截止 {period_end} 欠款合计"),
                store.fmt_money(total_debit), store.fmt_money(total_credit), store.fmt_money(running),
            ]
            tpl_docx = ex["path"]
            out_dir = store.data_root(user_id) / "statements_out"
            out_dir.mkdir(parents=True, exist_ok=True)
            fname_base = f"{_clean_name(unit_query)}截止{pe.year % 100:02d}.{pe.month:02d}月对账单_系统重制"
            out_docx = out_dir / f"{fname_base}.docx"
            out_xlsx = out_dir / f"{fname_base}.xlsx"
            return _write_statement_files(
                out_docx, out_xlsx, tpl_docx, unit_query, period_end, pe, body_rows, total_row_vals, running, total_debit, total_credit, store.d2(fe["cur_sum"]), store.d2(total_debit - fe["cur_sum"]),
                f"按该客户已有对账单《{ex['filename']}》（截止 {ex['cutoff_date']}）原版式与明细重制；正式往来确认（如旧尾款是否清零）请核对老板口径。",
            )

    # group sales by month label, payments individual/month
    month_sales: dict[str, float] = {}
    pay_groups: list[tuple[str, float, str]] = []
    for r in rows:
        amt = store.d2(r["amount"])
        if r["kind"] == "sale":
            try:
                d = dt.date.fromisoformat(r["biz_date"])
                lbl = f"{d.year}年{d.month}月"
            except ValueError:
                lbl = r["biz_date"][:7]
            month_sales[lbl] = store.d2(month_sales.get(lbl, 0.0) + amt)
        else:
            pay_groups.append((r["biz_date"], amt, r["method"] or "收款"))

    body_rows: list[list[str]] = []
    total_debit = store.d2(open_bal + sum(month_sales.values()))
    total_credit = store.d2(sum(a for _, a, _ in pay_groups))
    running = store.d2(open_bal)
    body_rows.append([f"期初承上欠款（截至{cutoff_bound or '建账日'}）", store.fmt_money(open_bal), "", store.fmt_money(running)])
    for lbl, s_amt in sorted(month_sales.items()):
        running = store.d2(running + s_amt)
        body_rows.append([lbl, store.fmt_money(s_amt), "", store.fmt_money(running)])
    for pdate, pamt, method in pay_groups:
        running = store.d2(running - pamt)
        body_rows.append([f"{pdate} {method}", "", store.fmt_money(pamt), store.fmt_money(running)])
    total_row_vals = [f"截止 {period_end} 欠款合计", store.fmt_money(total_debit), store.fmt_money(total_credit), store.fmt_money(running)]

    tpl_pref = [s for s in stmts if not s["is_copy"]] or stmts
    tpl_docx = (reconcile.pick_period_statement(tpl_pref) or {}).get("path") if tpl_pref else None
    out_dir = store.data_root(user_id) / "statements_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    fname_base = f"{_clean_name(unit_query)}截至{pe.year}{pe.month:02d}月{pe.day:02d}日对账单_系统生成"
    out_docx = out_dir / f"{fname_base}.docx"
    out_xlsx = out_dir / f"{fname_base}.xlsx"
    return _write_statement_files(
        out_docx, out_xlsx, tpl_docx, unit_query, period_end, pe, body_rows, total_row_vals, running, total_debit, total_credit, store.d2(sum(month_sales.values())), store.d2(open_bal),
        f"期初说明：{open_from}；本期发生仅统计系统已确认入账的开单与回款记录，未确认草稿不计入。",
    )


def _write_statement_files(out_docx, out_xlsx, tpl_docx, unit_query, period_end, pe, body_rows, total_row_vals, running, total_debit, total_credit, period_sales_val, open_bal_arg, note_txt) -> dict[str, Any]:
    out_dir = Path(out_docx).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    
    if tpl_docx and Path(tpl_docx).is_file():
        shutil.copy2(tpl_docx, out_docx)
        doc = docx.Document(str(out_docx))
        # update paragraphs mentioning 截止 / 大写 / 小写
        for p in doc.paragraphs:
            t = p.text
            if "截止" in t and ("尚欠" in t or "经核对" in t):
                p.text = f"经核对：截止 {pe.year}年{pe.month:02d}月{pe.day:02d}日，尚欠国圣工业有限公司（五星花）"
            elif "大写" in t and "元" in t:
                p.text = f"货款共计人民币大写：{store.rmb_upper(running)}。"
            elif "小写" in t:
                p.text = f"人民币小写：￥{store.fmt_money(running)}元（原始单据请双方核对）。"
        if doc.tables:
            tbl = doc.tables[0]
            proto = deepcopy(tbl.rows[1]._tr) if len(tbl.rows) > 1 else deepcopy(tbl.rows[0]._tr)
            for row in list(tbl.rows)[1:]:
                tbl._tbl.remove(row._tr)
            all_rows = body_rows + [total_row_vals]
            for vals in all_rows:
                tr = deepcopy(proto)
                tbl._tbl.append(tr)
                _set_docx_row_cells(tbl.rows[-1], vals)
        doc.save(str(out_docx))
    else:
        doc = docx.Document()
        doc.add_heading("成都国圣工业有限公司（五星花）对账单", 0)
        doc.add_paragraph(f"客户：{unit_query}   截止日期：{period_end}")
        doc.add_paragraph(f"货款共计人民币大写：{store.rmb_upper(running)}。")
        doc.add_paragraph(f"人民币小写：￥{store.fmt_money(running)}元。")
        tbl = doc.add_table(rows=1, cols=4)
        tbl.style = "Table Grid"
        hdr = ["欠款年月", "欠款金额/元", "收款金额/元", "期末欠款金额/元"]
        _set_docx_row_cells(tbl.rows[0], hdr)
        for vals in body_rows + [total_row_vals]:
            row = tbl.add_row()
            _set_docx_row_cells(row, vals)
        doc.add_paragraph("说明：未找到该客户历史 Word 对账单模板，本单为标准通用版式。")
        doc.add_paragraph("欠款人签字：________________")
        doc.save(str(out_docx))

    # companion xlsx
    wb = Workbook()
    ws = wb.active
    ws.title = "对账单"
    ws.append([f"成都国圣工业有限公司（五星花）对账单 - {unit_query}"])
    ws.cell(1, 1).font = Font(bold=True, size=14)
    ws.append([f"截止日期：{period_end}    大写：{store.rmb_upper(running)}    小写：￥{store.fmt_money(running)}"])
    ws.append(["欠款年月", "欠款金额/元", "收款金额/元", "期末欠款金额/元"])
    for c in range(1, 5):
        ws.cell(3, c).font = Font(bold=True)
        ws.cell(3, c).fill = PatternFill("solid", fgColor="D9E1F2")
        ws.column_dimensions[get_column_letter(c)].width = 28 if c == 1 else 20
    def _num_or_none(txt):
        t = str(txt or "").strip().replace(",", "").replace("￥", "")
        if not t:
            return None
        try:
            return float(t)
        except ValueError:
            return txt

    for vals in body_rows:
        ws.append([vals[0], _num_or_none(vals[1]), _num_or_none(vals[2]), _num_or_none(vals[3])])
        for cc in range(2, 5):
            ws.cell(ws.max_row, cc).number_format = "#,##0.00"
    ws.append([total_row_vals[0], _num_or_none(total_row_vals[1]), _num_or_none(total_row_vals[2]), _num_or_none(total_row_vals[3])])
    for c in range(1, 5):
        ws.cell(ws.max_row, c).font = Font(bold=True)
        if c >= 2:
            ws.cell(ws.max_row, c).number_format = "#,##0.00"
    ws.append([])
    ws.append([f"{note_txt}；金额口径：欠款{store.fmt_money(total_debit)} - 已收{store.fmt_money(total_credit)} = 期末{store.fmt_money(running)}"])
    wb.save(out_xlsx)
    wb.close()

    # readback verify docx & xlsx
    chk_doc = docx.Document(str(out_docx))
    last_cells_txt = [c.text for c in chk_doc.tables[-1].rows[-1].cells] if chk_doc.tables else []
    rb_doc_ok = any(store.fmt_money(running) in t for t in last_cells_txt)
    wb_c = load_workbook(out_xlsx, data_only=True)
    ws_c = wb_c.active
    rb_xlsx_ok = abs(float(ws_c.cell(4 + len(body_rows), 4).value or 0) - running) < 0.01
    rb_open_bal = store.d2(ws_c.cell(4, 4).value or 0)
    wb_c.close()

    return {
        "ok": True, "unit": unit_query, "period_end": period_end,
        "opening_balance": store.d2(open_bal_arg), "period_sales": store.d2(period_sales_val),
        "period_payments": store.d2(total_credit), "closing_balance": store.d2(running),
        "closing_rmb_upper": store.rmb_upper(running), "docx_file": str(out_docx), "xlsx_file": str(out_xlsx),
        "docx_template_used": Path(tpl_docx).name if tpl_docx else "标准通用版式（未找到该客户docx模板）",
        "notes": note_txt,
        "readback_docx_ok": rb_doc_ok, "readback_xlsx_ok": rb_xlsx_ok, "readback_verified": bool(rb_doc_ok and rb_xlsx_ok),
        "body_rows_count": len(body_rows),
    }
