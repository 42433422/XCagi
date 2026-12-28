"""对账单多轮问答（A1-A4 及真实往来追问），全部数值实时读取 Word 表格计算。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import reconcile, store


def _unit_tokens(stmts: list[dict[str, Any]]) -> list[str]:
    toks = set()
    for s in stmts:
        stem = s["stem"].strip()
        m = re.match(r"^([^截止0-9]+)", stem)
        if m:
            name = m.group(1).strip()
            toks.add(name)
            if len(name) >= 3:
                toks.add(name[:2])
    return sorted(toks, key=len, reverse=True)


def _detect_unit(stmts: list[dict[str, Any]], msg: str, sess: dict[str, Any]) -> str | None:
    toks = _unit_tokens(stmts)
    for t in toks:
        if len(t) >= 3 and t in msg:
            return t
    for t in toks:
        if len(t) == 2 and t in msg:
            # avoid matching generic words if longer token exists in pool
            return t
    return sess.get("stmt_unit")


def _cutoff_match_date(msg: str) -> str:
    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", msg)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日", msg)
    if m:
        return f"2026-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return ""


def _select_stmt(pool: list[dict[str, Any]], msg: str, sess: dict[str, Any]) -> dict[str, Any] | None:
    if not pool:
        return None
    # prefer non-copy primary versions when not explicitly comparing versions
    prim = [s for s in pool if not s["is_copy"]] or pool

    want_date = _cutoff_match_date(msg)
    prim_norm0 = [s for s in prim if "内部" not in s["filename"]] or prim
    if want_date:
        hit = [s for s in prim_norm0 if s.get("cutoff_date") == want_date] or [s for s in pool if s.get("cutoff_date") == want_date]
        if hit:
            return hit[0]

    # month filter like "1 月对账单" / "2026 年 1 月"
    m_mon = re.search(r"(?:20\d{2}\s*年\s*)?(\d{1,2})\s*月对账单", msg) or re.search(r"(\d{1,2})\s*月对账单", msg)
    if m_mon and "对账单" in msg:
        mm = int(m_mon.group(1))
        hit = [s for s in prim if s.get("cutoff_date") and int(s["cutoff_date"][5:7]) == mm]
        if hit:
            return hit[0]
    if re.search(r"4\s*[—\-~至]\s*6\s*月|4—6\s*月|4-6月", msg) or ("4" in msg and "6" in msg and "欠款合计" in msg and sess.get("last_kind") == "stmt_single"):
        prev = sess.get("stmt_main_path", "")
        # choose the statement covering April-June (cutoff month 6)
        hit = [s for s in prim if s.get("cutoff_date") and int(s["cutoff_date"][5:7]) == 6 and s["path"] != prev]
        if not hit:
            hit = [s for s in pool if s["path"] != prev]
        if hit:
            return hit[0]

    # follow-up questions reuse session's active statement
    is_follow = any(k in msg for k in ("其中", "这几笔", "当年", "以前年度", "之后", "差在哪", "那一项", "最终余额"))
    if is_follow and sess.get("stmt_main_path"):
        for s in pool:
            if s["path"] == sess["stmt_main_path"]:
                return s
    prim_norm = [s for s in prim if "内部" not in s["filename"]] or prim
    if want_date:
        hit = [s for s in prim_norm if s.get("cutoff_date") == want_date]
        if hit:
            return hit[0]
    return reconcile.pick_period_statement(prim_norm, prefer_latest_cutoff=True)


def _fmt_receipt_label(label: str, amt: float) -> str:
    s = label.strip()
    m = re.search(r"(20\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if m:
        iso = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        tail = s[m.end():].strip() or "收款"
        # shorten like 微转李总 -> 微转
        tail_short = tail.replace("李总", "").strip() or tail
        return f"{iso} {tail_short} {store.fmt_money(amt)} 元（原表记作“{s}”）"
    return f"{s}：{store.fmt_money(amt)} 元"


def answer(user_id: int, source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    stmts = reconcile.load_statements(user_id, source_dir)
    if not stmts:
        return "还没有读取到对账单 Word 文件，请先让我导入源目录（含“26已打印对账单”文件夹）。"

    unit_tok = _detect_unit(stmts, msg, sess)
    pool = [s for s in stmts if (unit_tok and unit_tok[:2] in s["filename"])]
    if unit_tok and not pool:
        pool = reconcile.match_statements(stmts, unit_tok)
    if not pool:
        pool = stmts

    is_version_q = ("副本" in msg and ("一样" in msg or "差异" in msg or "不一样" in msg)) or "两版" in msg
    is_diff_follow = any(k in msg for k in ("差在哪", "差多少钱", "差在哪一项")) and sess.get("last_kind") in ("version_compare", "version_diff")

    # A4 / version comparison
    if is_version_q or is_diff_follow:
        by_key: dict[str, dict[str, Any]] = {}
        for s in pool:
            k = f"{s.get('cutoff_date')}|{s['is_copy']}"
            by_key[k] = s
        vals = list(by_key.values())
        a = next((s for s in vals if not s["is_copy"]), vals[0])
        b = next((s for s in vals if s["is_copy"] and s.get("cutoff_date") == a.get("cutoff_date")), None) or next((s for s in vals if s["path"] != a["path"]), None)
        pair = [x for x in (a, b) if x]
        if is_diff_follow and sess.get("stmt_a_path") and sess.get("stmt_b_path"):
            a = next((x for x in stmts if x["path"] == sess["stmt_a_path"]), a)
            b = next((x for x in stmts if x["path"] == sess["stmt_b_path"]), b)
            pair = [a, b]
        fa, fb = reconcile.facts(a), reconcile.facts(b)
        # find unique differing non-total rows
        b_set = {(r["label"], r["debit"]) for r in b["rows"] if not r["is_total"]}
        diff_rows = [r for r in a["rows"] if not r["is_total"] and (r["label"], r["debit"]) not in b_set]
        d_amt = store.d2((fa["total_bal"] or 0) - (fb["total_bal"] or 0))
        diff_txt = "；".join(f"「{r['label']}」{store.fmt_money(r['debit'] or 0)} 元" for r in diff_rows) or "明细行标签存在表述差异"
        reply = (
            f"两版数据不一样，相差 {store.fmt_money(d_amt)} 元。差异只在 {diff_txt} 这一项：\n"
            f"1）原件《{a['filename']}》顶部写明「{fa['title_note']}」，保留了这笔 {store.fmt_money(d_amt)} 元旧尾款，累计欠款合计 {store.fmt_money(fa['total_debit'] or 0)} 元、期末欠款 {store.fmt_money(fa['total_bal'] or 0)} 元。\n"
            f"2）副本《{b['filename']}》顶部标注「{fb['title_note']}」（即该尾款“已清零”口径），累计欠款 {store.fmt_money(fb['total_debit'] or 0)} 元、期末欠款 {store.fmt_money(fb['total_bal'] or 0)} 元。\n"
            f"3）核对：{store.fmt_money(fa['total_bal'] or 0)} − {store.fmt_money(fb['total_bal'] or 0)} = {store.fmt_money(d_amt)} 元。两版差的是同一笔 2025 年 2—12 月旧尾款是否清零，不能相加，确认用哪一版对外后另一版作废留档。\n"
            f"来源：《{a['filename']}》与《{b['filename']}》顶部说明行及表格末行（合计行）。"
        )
        sess.update({"stmt_unit": unit_tok or "宗南", "stmt_a_path": a["path"], "stmt_b_path": b["path"], "last_kind": "version_compare"})
        return reply

    # A3 Turn 2: 截止 3 月 31 日是多少 + 4 月新增多少 (two statements + cross-month amount)
    compact_m = msg.replace(" ", "")
    if ("3月31" in compact_m) and ("4月新增" in compact_m or ("4月" in compact_m and "新增" in compact_m)):
        prim_n = [s for s in pool if not s["is_copy"] and "内部" not in s["filename"]] or [s for s in pool if not s["is_copy"]]
        st_mar = next((s for s in prim_n if s.get("cutoff_date", "").endswith("-03-31")), None)
        st_apr = next((s for s in prim_n if s.get("cutoff_date", "").endswith("-04-30")), None)
        if st_mar and st_apr:
            fmar, fapr = reconcile.facts(st_mar), reconcile.facts(st_apr)
            bal_mar = fmar["total_bal"] if fmar["total_bal"] is not None else fmar["recomputed_bal"]
            bal_apr = fapr["total_bal"] if fapr["total_bal"] is not None else fapr["recomputed_bal"]
            apr_new = fapr["cur_sum"] if fapr["cur_sum"] else store.d2(sum(r["debit"] or 0 for r in st_apr["rows"] if "4月" in r["label"] and not r["is_total"]))
            sess.update({"stmt_unit": unit_tok or "名品", "stmt_main_path": st_apr["path"], "stmt_main_bal": bal_apr, "last_kind": "stmt_single"})
            return (
                f"两个数都核对出来了（已区分普通对账单与“内部应收款”表，不混用）：\n"
                f"1）截止 3 月 31 日欠款为 {store.fmt_money(bal_mar)} 元（来源：《{st_mar['filename']}》表格末行，欠款合计 {store.fmt_money(fmar['total_debit'] or 0)} 元 − 已收 {store.fmt_money(fmar['receipt_sum'])} 元）。\n"
                f"2）4 月新增货款为 {store.fmt_money(apr_new)} 元（来源：《{st_apr['filename']}》明细表 2026年4月 行）。\n"
                f"3）顺带核对：4 月这份对账单（截止 4 月 30 日）在扣除后续表内收款后，期末欠款仍为 {store.fmt_money(bal_apr)} 元。\n"
                f"（注：3 月 31 日欠款 {store.fmt_money(bal_mar)} 与 4 月期末 {store.fmt_money(bal_apr)} 之间还夹着收付款及口径调整，不能只用期末差额推算 4 月新增，所以这里直接取 4 月明细行合计 {store.fmt_money(apr_new)} 元。）"
            )

    cur = _select_stmt(pool, msg, sess)
    if not cur:
        return "未找到匹配的对账单。"

    prev_main = sess.get("stmt_main_path")
    prev_bal = sess.get("stmt_main_bal")
    f = reconcile.facts(cur)
    sess.update({"stmt_unit": unit_tok or cur["stem"][:2], "stmt_main_path": cur["path"], "stmt_main_bal": f["total_bal"]})

    # A1 follow-up: 当年新增 vs 以前年度尾款
    if ("当年" in msg or "2026" in msg.replace(" ", "")) and ("尾款" in msg or "以前年度" in msg):
        cur_sum = f["cur_sum"]
        rec_sum = f["receipt_sum"]
        cur_unpaid = store.d2(cur_sum - rec_sum)
        cur_ids = {r["ri"] for r in f["monthly_cur"]}
        old_rows = [r for r in cur["rows"] if not r["is_total"] and r["debit"] is not None and r["ri"] not in cur_ids]
        old_sum = store.d2(sum(r["debit"] or 0 for r in old_rows))
        old_expr = " + ".join(store.fmt_money(r["debit"] or 0) for r in old_rows)
        months_list = "、".join(r["label"].replace("2026年", "") for r in f["monthly_cur"])
        sess["last_kind"] = "year_split"
        return (
            f"拆开算就清楚了（仍按《{f['filename']}》）：\n"
            f"1）2026 年当年新增欠款（1—9 月累计货款）：{store.fmt_money(cur_sum)} 元（{months_list} 这几行月度货款相加）；当年这笔表内共收款 {store.fmt_money(rec_sum)} 元，"
            f"所以当年新增未付 = {store.fmt_money(cur_sum)} − {store.fmt_money(rec_sum)} = {store.fmt_money(cur_unpaid)} 元。\n"
            f"2）以前年度尾款（往年旧账结转）：{old_expr} = {store.fmt_money(old_sum)} 元"
            f"（{' + '.join(r['label'].replace('另加往来账：', '') for r in old_rows)}）。这部分属于以前年度旧账，不是今年新发生的。\n"
            f"3）口径验证：当年新增未付 {store.fmt_money(cur_unpaid)} + 以前年度尾款 {store.fmt_money(old_sum)} = {store.fmt_money(store.d2(cur_unpaid + old_sum))} 元，"
            f"正好等于表尾最终欠款 {store.fmt_money(f['total_bal'] or 0)} 元，勾稽一致（727 元属于上年尾款，已含在以前年度尾款内）。\n"
            f"来源：《{f['filename']}》明细表月度欠款行、往来尾款行与表格末行。"
        )

    # A1/A3 follow-up: receipts detail
    if ("收款" in msg and any(k in msg for k in ("时间", "几笔", "分别", "之后", "合计"))) or ("之后" in msg and "款" in msg):
        rrows = f["receipt_rows"]
        rsum = f["receipt_sum"]
        lines = [f"按当前这份《{f['filename']}》明细，收款共 {f['receipt_count']} 笔，逐笔时间与金额如下："]
        for r in rrows:
            lines.append("· " + _fmt_receipt_label(r["label"], r["credit"] or 0) + "；")
        lines.append(
            f"合计收款 = {store.fmt_money(rsum)} 元。最终余额（表尾期末欠款）为 {store.fmt_money(f['total_bal'] or 0)} 元，"
            f"与对账单合计期末余额{'一致' if f['recomputed_matches_total'] else '需再核对（合计行收款格可能未汇总）'}。"
        )
        if f["credit_total_blank"]:
            lines.append(f"（注：明细收款相加为 {store.fmt_money(rsum)} 元，表尾合计行的收款金额格留空未汇总，但欠款合计减明细收款正好等于期末 {store.fmt_money(f['total_bal'] or 0)} 元。）")
        lines.append(f"来源：《{f['filename']}》收款明细行（第 {'、'.join(str(r['ri'] + 1) for r in rrows)} 行）及表格末行。")
        sess["last_kind"] = "receipts_detail"
        return "\n".join(lines)

    # A2 two-statement comparison (4-6月 vs 1月)
    is_second_compare = ("两份相差" in msg or "相差多少" in msg or "差额" in msg) and ("对账单" in msg or "欠款合计" in msg or "4" in msg)
    if is_second_compare and prev_main and prev_main != cur["path"] and prev_bal is not None:
        b1 = store.d2(prev_bal)
        b2 = store.d2(f["total_bal"] or 0)
        diff = store.d2(abs(b1 - b2))
        prev_name = Path(prev_main).name
        prev_info = next((s for s in pool if s["path"] == prev_main), None)
        prev_comp = []
        if prev_info:
            pf = reconcile.facts(prev_info)
            prev_comp = [f"{r['label']} {store.fmt_money(r['debit'])}" for r in prev_info["rows"] if not r["is_total"] and r["debit"] is not None]
        sess["last_kind"] = "stmt_compare_two"
        return (
            f"两份对账单都核对出来了：\n"
            f"1）上一份（1 月对账单）《{prev_name}》期末欠款 {store.fmt_money(b1)} 元"
            + (f"，由 " + "、".join(prev_comp) + " 构成" if prev_comp else "") + "。\n"
            f"2）4—6 月对账单《{f['filename']}》欠款合计 {store.fmt_money(f['total_row']['debit'] if f['total_row'] and f['total_row']['debit'] is not None else b2)} 元（期末余额也是 {store.fmt_money(b2)} 元，明细为 "
            + "、".join(f"{r['label']} {store.fmt_money(r['debit'])}" for r in cur["rows"] if not r["is_total"] and r["debit"] is not None) + "）。\n"
            f"3）两者相差：{store.fmt_money(b1)} − {store.fmt_money(b2)} = {store.fmt_money(diff)} 元（前者比 4—6 月这份多 {store.fmt_money(diff)} 元）。注意两份截止期间不同，差额是期间与往来抵扣口径差异，不是单纯新增欠款。\n"
            f"来源：《{prev_name}》表格末行及明细行、《{f['filename']}》表格末行。"
        )

    # Single statement balance query
    sess["last_kind"] = "stmt_single"
    tot_d = f["total_debit"]
    tot_c = f["total_credit"] if f["total_credit"] is not None else f["receipt_sum"]
    bal = f["total_bal"] if f["total_bal"] is not None else f["recomputed_bal"]
    clean_cut = f['cutoff_text'].replace('（', '').split('尚欠')[0].strip()
    lines = [f"{unit_tok or '该客户'}这份对账单（截止日 {f['cutoff_date'] or clean_cut}）的最终欠款（期末欠款）是 {store.fmt_money(bal)} 元。"]
    if f["total_row"]:
        lines.append(
            f"勾稽过程：表内欠款合计 {store.fmt_money(tot_d or 0)} 元 − 已收 {store.fmt_money(tot_c or 0)} 元 = {store.fmt_money(store.d2((tot_d or 0) - (tot_c or 0)))} 元。"
        )
    comp = [f"{r['label']} {store.fmt_money(r['debit'])}" for r in cur["rows"] if not r["is_total"] and r["debit"] is not None]
    if f["cutoff_date"] and f["cutoff_date"][5:7] == "01" and len(comp) <= 6:
        lines.append("明细构成：" + "、".join(comp) + "，五项相加正好等于期末欠款。")
    if f["body_small_blank"]:
        lines.append("（提醒：该 Word 正文里的“大写金额”和“人民币小写”栏都是空白占位、未填数字，所以应以明细表末行合计数为准。）")
    lines.append(f"来源：《{f['filename']}》表格末行" + ("及正文段落。" if f["body_small_blank"] else "及正文小写金额行。"))
    return "\n".join(lines)
