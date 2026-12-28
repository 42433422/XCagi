"""折点彩色应收汇总（侯雪梅 26年回款）：动态定位横向彩色区块，90% 折点，写副本并回读。"""

from __future__ import annotations

import datetime as dt
import re
import shutil
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import column_index_from_string, get_column_letter

from . import store

SHEET_NAME = "26年回款"
BLOCK_ALIASES = {
    "名品": "名品", "晶美鑫": "名品",
    "欣亿": "欣亿",
    "半岛": "半岛风情", "半岛风情": "半岛风情",
    "侯雪梅": "侯雪梅",
    "金汉武": "金武汉", "金武汉": "金武汉", "金汉武家私": "金武汉",
}


def _canon_block_key(text: str) -> str:
    t = re.sub(r"\s+", "", str(text or ""))
    for k, v in BLOCK_ALIASES.items():
        if k in t:
            return v
    return t


def find_source_book(source_dir: str) -> Path | None:
    for cand in (Path(source_dir) / "26年出货单打印" / "侯雪梅.xlsx", Path(source_dir) / "侯雪梅.xlsx"):
        if cand.is_file():
            return cand
    base = Path(source_dir)
    if base.is_dir():
        for p in sorted(base.rglob("侯雪梅.xlsx")):
            if not p.name.startswith("~$"):
                return p
    return None


def detect_blocks(ws, wsv) -> list[dict[str, Any]]:
    max_c = ws.max_column or 1
    starts = [c for c in range(1, max_c + 1) if ws.cell(5, c).value and "销售应收款" in str(ws.cell(5, c).value)]
    blocks: list[dict[str, Any]] = []
    for idx, s in enumerate(starts):
        limit = starts[idx + 1] - 1 if idx + 1 < len(starts) else min(max_c, s + 10)
        f6_s = ws.cell(6, s).value
        m_recv = re.search(r"(?:SUBTOTAL\(\s*9\s*,\s*|SUM\()\$?([A-Z]+)\$?\d+", str(f6_s or ""), re.I)
        if not m_recv:
            continue
        c_recv = column_index_from_string(m_recv.group(1).upper())
        # paid column from next SUM/SUBTOTAL formula in row 6 after col s
        c_paid = None
        for cc in range(s + 1, limit + 1):
            fv = str(ws.cell(6, cc).value or "")
            mp = re.search(r"SUBTOTAL\(\s*9\s*,\s*\$?([A-Z]+)\$?\d+", fv, re.I)
            if mp and "SUBTOTAL" in fv.upper():
                c_paid = column_index_from_string(mp.group(1).upper())
                break
        if not c_paid:
            c_paid = c_recv + 1
        # owe column: row6 formula '=X6-Y6' referencing col letter(s)
        s_let = get_column_letter(s)
        c_owe = None
        for cc in range(s + 1, limit + 2):
            fv = str(ws.cell(6, cc).value or "").replace(" ", "").upper()
            if re.fullmatch(rf"={s_let}6-[A-Z]+6", fv):
                c_owe = cc
                break
        if not c_owe:
            c_owe = c_recv + 2

        hdr_recv = str(ws.cell(8, c_recv).value or "")
        # detect 90% base column from detail formulas
        c_base = None
        discount_rate = 1.0
        for rr in range(10, min(ws.max_row or 60, 90) + 1):
            fv = str(ws.cell(rr, c_recv).value or "")
            mb = re.search(r"\$?([A-Z]+)\$?\d+\s*\*\s*90\s*%", fv)
            if mb:
                c_base = column_index_from_string(mb.group(1).upper())
                discount_rate = 0.9
                break
        if c_base is not None or ("已提点" in hdr_recv and "不提点" not in hdr_recv):
            discount_rate = 0.9
            if c_base is None:
                c_base = limit - 1 if limit - 1 > c_owe else c_owe + 1

        # last business row: cells in date/order/note or numeric (non-formula) base/recv/paid
        last_biz = 9
        for rr in range(10, min(ws.max_row or 300, 300) + 1):
            if "合计" in str(ws.cell(rr, s).value or "") or "合计" in str(ws.cell(rr, c_recv).value or ""):
                continue
            head_vals = [ws.cell(rr, cc).value for cc in (s, s + 1, s + 2)]
            has_head = any(v is not None and not (isinstance(v, str) and v.startswith("=")) for v in head_vals)
            num_vals = [ws.cell(rr, cc).value for cc in {c_base or 0, c_recv, c_paid} if cc and cc > 0]
            has_num = any(isinstance(v, (int, float)) for v in num_vals)
            if has_head or has_num:
                last_biz = rr

        # running balance vs simple difference for c_owe detail rows
        running_owe = False
        for rr in range(11, last_biz + 1):
            fv = str(ws.cell(rr, c_owe).value or "").replace(" ", "")
            if fv.startswith("=") and "+" in fv[1:] and "-" in fv[1:]:
                running_owe = True
                break

        blocks.append({
            "s": s,
            "name": str(ws.cell(3, s).value or "").strip() or f"区块{idx + 1}",
            "c_key": _canon_block_key(str(ws.cell(3, s).value or "")),
            "c_recv": c_recv, "c_paid": c_paid, "c_owe": c_owe, "c_base": c_base,
            "rate": discount_rate, "last_biz": last_biz, "running_owe": running_owe,
            "limit": limit,
        })
    return blocks


def compute_block_state(wb, wbv, b: dict[str, Any], extra_recv_sum: float = 0.0, extra_base_sum: float = 0.0) -> dict[str, Any]:
    ws = wb[SHEET_NAME]
    wsv_s = wbv[SHEET_NAME]
    max_scan = min(ws.max_row or 300, 300)
    base_sum = 0.0
    recv_sum = 0.0
    paid_sum = 0.0
    owe_last = 0.0
    running_bal = 0.0
    # derive row-level recv & paid & balance deterministically from original cached values + written values
    for r in range(10, max_scan + 1):
        s = b["s"]
        head_vals = [ws.cell(r, cc).value for cc in (s, s + 1, s + 2)]
        has_head = any(v is not None and not (isinstance(v, str) and v.startswith("=")) for v in head_vals)
        row_vals = {}
        for key, cc in (("recv", b["c_recv"]), ("paid", b["c_paid"]), ("base", b["c_base"]), ("owe", b["c_owe"])):
            v = ws.cell(r, cc).value if cc else None
            if isinstance(v, (int, float)):
                row_vals[key] = float(v)
            else:
                cv = wsv_s.cell(r, cc).value if cc else None
                row_vals[key] = float(cv) if isinstance(cv, (int, float)) else 0.0
        is_biz = has_head or (row_vals["base"] != 0) or (isinstance(ws.cell(r, b["c_recv"]).value, (int, float)) and row_vals["recv"] != 0) or (isinstance(ws.cell(r, b["c_paid"]).value, (int, float)) and row_vals["paid"] != 0)
        if not is_biz:
            continue
        base_sum += row_vals["base"]
        recv_sum += row_vals["recv"]
        paid_sum += row_vals["paid"]
        if b["running_owe"]:
            running_bal = running_bal + row_vals["recv"] - row_vals["paid"]
        else:
            running_bal = row_vals["recv"] - row_vals["paid"]
        owe_last = running_bal

    lend_bal = wsv_s.cell(7, b["c_owe"]).value
    lend_bal = float(lend_bal) if isinstance(lend_bal, (int, float)) else 0.0
    # 往来账结存取 row7 缓存；销售下欠合计按原 row6 公式口径 应收合计 - 实收合计
    sale_owe_sum = store.d2(recv_sum - paid_sum)
    end_total = store.d2(sale_owe_sum + lend_bal)
    return {
        "name": b["name"], "rate": b["rate"], "base_sum": store.d2(base_sum), "recv_sum": store.d2(recv_sum),
        "paid_sum": store.d2(paid_sum), "sale_owe": sale_owe_sum, "lend_bal": store.d2(lend_bal),
        "end_total": end_total, "last_biz": max(b["last_biz"], 0), "detail_owe_last": store.d2(owe_last),
    }


def write_cell_num(ws, row: int, col: int, val: float) -> None:
    c = ws.cell(row, col)
    if isinstance(c.value, type(None)) or True:
        c.value = round(float(val), 2)


def generate_discount_summary(
    user_id: int,
    source_dir: str,
    entries: list[dict[str, Any]] | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """entries: [{'block'/'unit': '金汉武'/'名品'..., 'amount'/'base': 主剂基数金额, 'no_discount': 不返点金额, 'paid': 实收, 'date': 'YYYY-MM-DD', 'order_no':..., 'note':...}]"""
    src = find_source_book(source_dir)
    if not src:
        return {"ok": False, "error": f"未在源目录找到侯雪梅.xlsx（含 26年回款 折点表）：{source_dir}"}
    src_hash_before = store.sha256_file(src)
    ldir = store.data_root(user_id) / "ledger_copies"
    ldir.mkdir(parents=True, exist_ok=True)
    target = Path(out_path) if out_path else ldir / "侯雪梅_折点应收汇总副本.xlsx"

    fresh = not target.exists()
    shutil.copy2(src, target)
    wb = load_workbook(target)
    wbv = load_workbook(src, data_only=True)
    if SHEET_NAME not in wb.sheetnames:
        wb.close()
        return {"ok": False, "error": "侯雪梅.xlsx 中不存在 26年回款 工作表"}
    ws = wb[SHEET_NAME]
    wsv = wbv[SHEET_NAME]
    blocks = detect_blocks(ws, wsv)
    if not blocks:
        wb.close()
        return {"ok": False, "error": "未能识别 26年回款 的彩色客户区块"}

    entries = list(entries or [])
    added: list[dict[str, Any]] = []
    # group entries by block index
    by_block: dict[int, list[dict[str, Any]]] = {}
    unmatched: list[dict[str, Any]] = []
    for e in entries:
        key = _canon_block_key(str(e.get("block") or e.get("unit") or e.get("customer") or ""))
        matched_idx = None
        for bi, b in enumerate(blocks):
            if b["c_key"] and (key == b["c_key"] or key in b["name"] or b["c_key"] in key):
                matched_idx = bi
                break
        if matched_idx is None:
            unmatched.append(e)
        else:
            by_block.setdefault(matched_idx, []).append(e)
    if unmatched:
        wb.close()
        return {
            "ok": False,
            "error": "以下客户在折点表中未匹配到对应彩色区块：" + "、".join(str(u.get("block") or u.get("unit")) for u in unmatched)
            + "。现有区块：" + "、".join(b["name"] for b in blocks),
        }

    for bi, items in by_block.items():
        b = blocks[bi]
        row_ptr = b["last_biz"] + 1
        # compute running base balance before new rows (cached values from source)
        owe_prev_row = row_ptr - 1
        prev_owe_val = wsv.cell(owe_prev_row, b["c_owe"]).value
        prev_owe = float(prev_owe_val) if isinstance(prev_owe_val, (int, float)) else 0.0
        for e in items:
            base_amt = store.d2(e.get("amount", e.get("base", 0)) or 0)
            no_disc = store.d2(e.get("no_discount") or 0)
            paid = store.d2(e.get("paid") or 0)
            rate = 0.9 if b["rate"] == 0.9 else 1.0
            recv = store.d2(base_amt * rate + no_disc) if b["rate"] == 0.9 else store.d2(base_amt + no_disc)
            # find next empty row not marked 合计
            while row_ptr <= (ws.max_row or 0) + 50 and (
                "合计" in str(ws.cell(row_ptr, b["s"]).value or "")
            ):
                row_ptr += 1
            r = row_ptr
            d_str = str(e.get("date") or dt.date.today().isoformat())
            try:
                d_obj = dt.date.fromisoformat(d_str[:10])
                ws.cell(r, b["s"]).value = d_obj
                ws.cell(r, b["s"]).number_format = "yyyy/m/d"
            except ValueError:
                ws.cell(r, b["s"]).value = d_str
            ws.cell(r, b["s"] + 1).value = e.get("order_no") or None
            ws.cell(r, b["s"] + 2).value = e.get("note") or ("送货" if paid == 0 else ("收款" if base_amt == 0 and paid else "送货/收款"))
            if b["rate"] == 0.9 and b.get("c_base"):
                ws.cell(r, b["c_base"]).value = base_amt
                if no_disc:
                    # keep formula-equivalent numeric result (base*90% + no_discount)
                    pass
            ws.cell(r, b["c_recv"]).value = recv
            ws.cell(r, b["c_paid"]).value = paid if paid else None
            if b["running_owe"]:
                new_owe = store.d2(prev_owe + recv - paid)
            else:
                # 与模板单行下欠公式 =D10-E10 一致
                new_owe = store.d2(recv - paid)
            ws.cell(r, b["c_owe"]).value = new_owe
            prev_owe = new_owe
            added.append({
                "block": b["name"], "row": r, "rate": rate, "base": base_amt, "no_discount": no_disc,
                "recv": recv, "paid": paid, "owe": new_owe,
                "formula": f"{base_amt:g}×90%" + (f"+{no_disc:g}" if no_disc else "") + f"={recv:g}" if rate == 0.9 else f"{recv:g}（不提点）",
            })
            row_ptr += 1

    # recompute summary values for every block from actual workbook rows (formulas cached from wbv for untouched rows + new values)
    block_summaries = []
    for b in blocks:
        st = compute_block_state(wb, wbv, b)
        # last_biz for position of final row is max of original last_biz and our written rows
        ws_last = b["last_biz"]
        for ad in added:
            if ad["block"] == b["name"]:
                ws_last = max(ws_last, ad["row"])
        # write row6 aggregates into original positions: col s (应收合计), col c_recv (实收合计), col c_owe (下欠合计)
        write_cell_num(ws, 6, b["s"], st["recv_sum"])
        write_cell_num(ws, 6, b["c_recv"], st["paid_sum"])
        write_cell_num(ws, 6, b["c_owe"], st["sale_owe"])
        # row4 end total incl lend at c_owe, row7 lend balance kept numeric for readback
        write_cell_num(ws, 4, b["c_owe"], st["end_total"])
        write_cell_num(ws, 7, b["c_owe"], st["lend_bal"])
        st["last_row_used"] = ws_last
        block_summaries.append(st)

    # top summary cells from original row 2 formulas referencing row4 / row6 / c_owe columns
    top_total = sum(b["end_total"] for b in block_summaries)
    sale_owe_total = sum(b["sale_owe"] for b in block_summaries)
    paid_total = sum(b["paid_sum"] for b in block_summaries)
    if wsv["A2"].value is not None:
        write_cell_num(ws, 2, 1, top_total)
    if wsv["K2"].value is not None:
        write_cell_num(ws, 2, 11, sale_owe_total)
    if wsv["H2"].value is not None:
        write_cell_num(ws, 2, 8, paid_total)
    # E2 = 26销售金额 (sum of base sums for 90% blocks + recv sums for non-discount blocks)
    sales_base_total = sum((b["base_sum"] if b["rate"] == 0.9 else b["recv_sum"]) for b in block_summaries)
    if wsv["E2"].value is not None:
        write_cell_num(ws, 2, 5, sales_base_total)

    # clean readable summary sheet (cloned workbook extra tab, never alters 26年回款 layout)
    sum_name = "折点应收汇总"
    if sum_name in wb.sheetnames:
        del wb[sum_name]
    sws = wb.create_sheet(sum_name, 0)
    title_fill = PatternFill("solid", fgColor="1F4E78")
    head_fill = PatternFill("solid", fgColor="D9E1F2")
    alt_fills = ["FCE4D6", "E2EFDA", "FFF2CC", "F8CBAD", "DDEBF7"]
    thin = Side(style="thin", color="808080")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    sws.merge_cells("A1:J1")
    sws["A1"] = f"侯雪梅 26年回款折点应收汇总（生成时间 {dt.datetime.now().strftime('%Y-%m-%d %H:%M')}，规则：主剂基数×90%+不返点，不提点区块按全额）"
    sws["A1"].font = Font(bold=True, size=12, color="FFFFFF")
    sws["A1"].fill = title_fill
    sws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    sws.row_dimensions[1].height = 28
    headers = ["客户区块", "折点规则", "主剂/基数合计", "折后应收合计", "实收合计", "销售下欠(不含往来)", "往来账结存", "期末欠款(含往来)", "26年回款表区块", "明细定位"]
    sws.append([])
    sws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = sws.cell(3, c)
        cell.font = Font(bold=True)
        cell.fill = head_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for i, b in enumerate(block_summaries):
        blk_meta = blocks[i]
        r = 4 + i
        row_vals = [
            b["name"], "主剂×90%+不返点" if b["rate"] == 0.9 else "不提点(全额)", b["base_sum"] if b["rate"] == 0.9 else b["recv_sum"],
            b["recv_sum"], b["paid_sum"], b["sale_owe"], b["lend_bal"], b["end_total"],
            f"{get_column_letter(blk_meta['s'])}列起 / {blk_meta['name']}", f"第10~{b['last_row_used']}行",
        ]
        for c, v in enumerate(row_vals, 1):
            cell = sws.cell(r, c)
            cell.value = v
            cell.border = border
            cell.fill = PatternFill("solid", fgColor=alt_fills[i % len(alt_fills)])
            if 3 <= c <= 8:
                cell.number_format = "#,##0.00"
    tr = 4 + len(block_summaries)
    sws.cell(tr, 1).value = "合计"
    for col_idx, key in ((4, "recv_sum"), (5, "paid_sum"), (6, "sale_owe"), (7, "lend_bal"), (8, "end_total")):
        sws.cell(tr, col_idx).value = store.d2(sum(b[key] for b in block_summaries))
        sws.cell(tr, col_idx).number_format = "#,##0.00"
    for c in range(1, 11):
        sws.cell(tr, c).font = Font(bold=True)
        sws.cell(tr, c).border = border
        sws.cell(tr, c).fill = PatternFill("solid", fgColor="D9D9D9")
    widths = [14, 16, 16, 16, 14, 18, 14, 18, 20, 16]
    for c, w in enumerate(widths, 1):
        sws.column_dimensions[get_column_letter(c)].width = w

    wb.save(target)
    wb.close()
    wbv.close()

    src_hash_after = store.sha256_file(src)
    # readback verification (data_only=True)
    chk = load_workbook(target, data_only=True)
    cws = chk[SHEET_NAME]
    rb_ok = abs(float(cws.cell(2, 1).value or 0) - top_total) < 0.02
    added_rb = True
    for ad in added:
        b_idx = next(i for i, b in enumerate(blocks) if b["name"] == ad["block"])
        bm = blocks[b_idx]
        v = cws.cell(ad["row"], bm["c_recv"]).value
        if not isinstance(v, (int, float)) or abs(float(v) - ad["recv"]) >= 0.01:
            added_rb = False
    sum_rb = float(chk[sum_name].cell(tr, 8).value or 0)
    chk.close()
    rb_ok = rb_ok and added_rb and abs(sum_rb - top_total) < 0.02

    return {
        "ok": True, "file": str(target), "sheet": SHEET_NAME, "summary_sheet": sum_name,
        "blocks": block_summaries, "added": added, "top_total": store.d2(top_total),
        "sale_owe_total": store.d2(sale_owe_total), "paid_total": store.d2(paid_total),
        "readback_verified": rb_ok, "source_original_untouched": src_hash_before == src_hash_after,
        "fresh_copy": fresh,
    }


def handle_chat(user_id: int, base: str, msg: str, sess: dict[str, Any]) -> dict[str, Any] | None:
    """Strictly gated 折点 commands; returns None when not a 折点/90%应收汇总 request."""
    if "折点" not in msg and not ("90%" in msg and ("回款" in msg or "应收" in msg)) and not ("提点" in msg and "汇总" in msg):
        return None

    # add discounted entry & regenerate, or pure summary recompute of existing sheet
    is_query_only = not any(v in msg for v in ("计入", "录入", "写入", "记一笔", "加一笔", "新增")) and not re.search(r"[\d.]+\s*元", msg)
    entries: list[dict[str, Any]] = []
    if not is_query_only:
        # parse entries like: 名品 基数1000 / 金汉武 1292 折点，实收 0
        blk_name = None
        for k in sorted(BLOCK_ALIASES.keys(), key=len, reverse=True):
            if k in msg:
                blk_name = k
                break
        # avoid grabbing 90 as base amount
        m_amt2 = re.search(r"(?:金额|货款|主剂|基数|这笔)\s*[:：]?\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*元", msg.replace(",", ""))
        amt = None
        if m_amt2:
            amt = float(m_amt2.group(1) or m_amt2.group(2))
        else:
            nums = [float(x) for x in re.findall(r"(?<![\d.])(\d{3,}(?:\.\d+)?)(?![\d.])", msg)]
            if nums:
                amt = nums[0]
        m_paid = re.search(r"(?:实收|已收|收款)\s*[:：]?\s*(\d+(?:\.\d+)?)", msg)
        paid = float(m_paid.group(1)) if m_paid else 0.0
        m_nd = re.search(r"不返点\s*[:：]?\s*(\d+(?:\.\d+)?)", msg)
        nd = float(m_nd.group(1)) if m_nd else 0.0
        if amt is not None and blk_name:
            entries.append({
                "block": blk_name, "amount": amt, "paid": paid, "no_discount": nd,
                "date": dt.date.today().isoformat(), "note": "对话登记折点货款",
            })

    r = generate_discount_summary(user_id, base, entries=entries)
    if not r.get("ok"):
        return {"reply": f"折点汇总生成未成功：{r.get('error')}", "intent": "discount_fail"}
    lines = []
    if r["added"]:
        lines.append("已把新增折点业务写入 Mod 台账副本（未改动桌面原文件，且在原表预留行内填入数值、不挤压右侧其他彩色区块）：")
        for a in r["added"]:
            lines.append(f"· 区块「{a['block']}」第 {a['row']} 行：算式 {a['formula']} 元 → 折后应收 {store.fmt_money(a['recv'])} 元，实收 {store.fmt_money(a['paid'])} 元，该行下欠 {store.fmt_money(a['owe'])} 元。")
    else:
        lines.append("已按原「26年回款」工作表重新核算全部彩色区块折点与结存（桌面原文件未改动）：")
    for b in r["blocks"]:
        rule = "90%折点" if b["rate"] == 0.9 else "不提点"
        lines.append(
            f"· {b['name']}（{rule}）：销售折后应收 {store.fmt_money(b['recv_sum'])} − 实收 {store.fmt_money(b['paid_sum'])} = 下欠 {store.fmt_money(b['sale_owe'])} 元；"
            f"往来账结存 {store.fmt_money(b['lend_bal'])} 元 → 期末含往来欠款 **{store.fmt_money(b['end_total'])} 元**。"
        )
    lines.append(
        f"总计：期末含往来欠款 **{store.fmt_money(r['top_total'])} 元**（销售下欠合计 {store.fmt_money(r['sale_owe_total'])} + 往来结存合计），"
        f"累计实收 {store.fmt_money(r['paid_total'])} 元。铁律公式：主剂金额 × 90% + 不返点金额。"
    )
    lines.append(f"折点汇总文件（保留原彩色版式的副本 + 新增「折点应收汇总」彩色汇总页，写后回读一致={r['readback_verified']}，原表 sha256 未变={r['source_original_untouched']}）：\n{r['file']}")
    return {"reply": "\n".join(lines), "intent": "discount_summary", "files": [r["file"]]}
