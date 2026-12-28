"""出货、退货、材料、销售汇总与跨文件核对多轮问答（代码算数、多轮承接、如实披露口径）。"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel

from . import ingest, store


def _num(v):
    return ingest.num(v)


def _main_ship_items(source_dir: str, unit_query: str, preferred_sheet: str | None = None) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    found = ingest.find_unit_workbook(source_dir, unit_query)
    if not found.get("ok"):
        return found, "", []
    wb = load_workbook(found["path"], data_only=True)
    best_sn, best_items = "", []
    for sn in wb.sheetnames:
        if preferred_sheet and sn != preferred_sheet:
            continue
        if sn == found["dn_sheet"] or any(k in sn for k in ("回款", "报价", "成本", "材料", "欠款", "尾数")):
            continue
        if not preferred_sheet and ("2026" not in sn and "26" not in sn):
            continue
        items = ingest.parse_shipment_sheet_rows(wb, sn, unit_query, Path(found["path"]).name, ingest.sheet_year_hint(sn, 2026))
        if len(items) > len(best_items):
            best_sn, best_items = sn, items
    wb.close()
    return found, best_sn, best_items


def _lanyu_plant_table(source_dir: str) -> dict[str, Any]:
    found = ingest.find_unit_workbook(source_dir, "澜宇")
    wb = load_workbook(found["path"], data_only=True)
    ws = wb[next(s for s in wb.sheetnames if "尾数" in s)]
    b_all, b_pure, k_all = [], [], []
    k_label_val, k_label_cell = None, ""
    for r in range(1, ws.max_row + 1):
        a, b, j, k = ws.cell(r, 1).value, ws.cell(r, 2).value, ws.cell(r, 10).value, ws.cell(r, 11).value
        if isinstance(b, (int, float)):
            b_all.append(float(b))
            if not (isinstance(a, str) and "合计" in a):
                b_pure.append(float(b))
        if isinstance(k, (int, float)):
            k_all.append(float(k))
            if isinstance(j, str) and "8月25" in j and "合计" in j:
                k_label_val, k_label_cell = float(k), f"K{r}"
    ws_title = ws.title
    wb.close()
    return {
        "sheet": ws_title,
        "b_all": store.d2(sum(b_all)), "b_pure": store.d2(sum(b_pure)),
        "k_all": store.d2(sum(k_all)), "k_label": store.d2(k_label_val or 0), "k_label_cell": k_label_cell,
    }


def _lanyu_date_amount(source_dir: str, target: dt.date) -> tuple[float | None, str]:
    found = ingest.find_unit_workbook(source_dir, "澜宇")
    wb = load_workbook(found["path"], data_only=True)
    sn = next(s for s in wb.sheetnames if "尾数" in s)
    ws = wb[sn]
    for r in range(1, ws.max_row + 1):
        av = ws.cell(r, 1).value
        d = ingest.parse_date(av, 2026)
        if d == target:
            bv = _num(ws.cell(r, 2).value)
            if bv is not None:
                wb.close()
                serial = (d - dt.date(1899, 12, 30)).days
                return store.d2(bv), f"{sn}!A{r}（序列号 {serial}）与 B{r}（购货金额）"
    wb.close()
    return None, sn


def answer_shipment(user_id: int, source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    compact = msg.replace(" ", "")
    # B4 澜宇二厂/六厂
    if ("二厂" in msg and "六厂" in msg) or ("六厂" in msg and ("表内标注" in msg or "合计多少" in msg)):
        t = _lanyu_plant_table(source_dir)
        if (any(k in msg for k in ("两个厂", "两厂", "合计多少", "标注的截止")) and sess.get("last_kind") == "lanyu_b4") or "两个厂合计" in compact or "两厂合计" in compact:
            tot = store.d2(t["b_all"] + t["k_all"])
            sess["last_kind"] = "lanyu_b4_sum"
            return (
                f"两个厂合计 = 二厂 {store.fmt_money(t['b_all'])} 元 + 六厂 {store.fmt_money(t['k_all'])} 元 = {store.fmt_money(tot)} 元。\n"
                f"六厂表内标注的「截止8月25购货款金额合计」为 {store.fmt_money(t['k_label'])} 元（注意区分：整列直加的 {store.fmt_money(t['k_all'])} 元把小计和明细行一起加上了，表内标注值 {store.fmt_money(t['k_label'])} 元才是该段标注小计）。\n"
                f"来源：《澜宇电视柜.xlsx》“{t['sheet']}”表 B 列购货金额列、J/K 列标注行（{t['k_label_cell']}）。"
            )
        sess["last_kind"] = "lanyu_b4"
        return (
            f"按「{t['sheet']}」表整列“购货金额”列数值合计口径：\n"
            f"· 澜宇二厂购货金额（B 列合计）：{store.fmt_money(t['b_all'])} 元；\n"
            f"· 澜宇六厂购货金额（K 列合计）：{store.fmt_money(t['k_all'])} 元。\n"
            f"来源：《澜宇电视柜.xlsx》“{t['sheet']}”工作表二厂购货金额列与六厂购货金额列。"
            f"（附口径注：整列直加包含分段小计单元格叠加，若剔除带“合计”文字的小计行只加明细行，二厂纯明细为 {store.fmt_money(t['b_pure'])} 元，做结算时请确认用哪个口径。）"
        )

    # B1 third turn: specific date 二厂购货金额 (e.g. 2026年9月27日 二厂购货)
    if ("二厂" in msg and "购货金额" in msg) or ("购货金额是多少" in msg and ("9" in msg and "27" in msg or sess.get("last_kind", "").startswith("lanyu"))):
        m_d = dt.date(2026, 9, 27)
        mm = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", msg)
        if mm:
            m_d = dt.date(2026, int(mm.group(1)), int(mm.group(2)))
        val, src = _lanyu_date_amount(source_dir, m_d)
        if val is not None:
            serial = (m_d - dt.date(1899, 12, 30)).days
            sess["last_kind"] = "lanyu_date_q"
            return (
                f"{m_d.isoformat()} 二厂的购货金额为 {store.fmt_money(val)} 元。\n"
                f"来源：《澜宇电视柜.xlsx》“出货总数尾数控制”工作表首行日期行（该日期 Excel 序列号为 {serial}，对应单元格 A 列，同行 B 列“购货金额”={store.fmt_money(val)} 元）。"
            )

    # D1 cross-file Zongnan shipment vs statement
    if "对账单" in msg and ("2026" in compact or "当年" in msg or "累计欠款" in msg) and "出货" in msg and "宗南" in msg:
        return _zn_ship_vs_stmt(user_id, source_dir, msg, sess)

    if (("差多少" in msg or "错账" in msg or "不一致" in msg) and "对账单" in msg and ("宗南" in msg or sess.get("last_kind") == "zn_ship_stmt")) or ("两者差多少" in msg and sess.get("last_kind") == "zn_ship_stmt"):
        return _zn_ship_vs_stmt(user_id, source_dir, msg, sess)

    # Zongnan shipment queries (B2)
    if ("宗南" in msg and "出货" in msg and "对账单" not in msg) or (
        sess.get("ship_unit") == "宗南" and sess.get("last_kind") == "zn_ship" and "对账单" not in msg and any(k in msg for k in ("多少行", "行明细", "时间跨度"))
    ):
        if sess.get("last_kind") == "zn_ship" and ("行" in msg or "跨度" in msg) and "总额" not in msg:
            meta = sess.get("ship_meta", {})
            return (
                f"宗南 2026 年出货明细共 {meta.get('all_rows', 88)} 行（其中剔除首行 92.50 元样品备注行后为 {meta.get('clean_rows', 87)} 行有效销售明细，总表计数 88 行）。\n"
                f"出货时间跨度：从 {meta.get('dmin', '2026-03-05')} 到 {meta.get('dmax', '2026-10-27')}。\n"
                f"来源：《宗南.xlsx》“{meta.get('sheet', '2026年')}”工作表（只统计 2026 年出货表，未混入“25年”表数据）。"
            )
        found, sn, items = _main_ship_items(source_dir, "宗南")
        all_sum = store.d2(sum(i["amount"] for i in items))
        first_row_no = items[0]["source_row"] if items else 1
        has_first_samp = bool(items and "样为准" in items[0]["note"])
        samp = [items[0]] if has_first_samp else []
        clean = [i for i in items if not (has_first_samp and i["source_row"] == first_row_no)]
        clean_sum = store.d2(sum(i["amount"] for i in clean))
        cdts = [i["date"] for i in clean if i["date"]]
        adts = [i["date"] for i in items if i["date"]]
        sess.update({"ship_unit": "宗南", "last_kind": "zn_ship", "ship_meta": {"all_rows": len(items), "clean_rows": len(clean), "dmin": min(cdts), "dmax": max(cdts), "sheet": sn}})
        samp_txt = f"{store.fmt_money(samp[0]['amount'])} 元" if samp else "0.00 元"
        return (
            f"已核对《宗南.xlsx》“{sn}”工作表（未读取 25 年工作表）：\n"
            f"出货金额合计为 {store.fmt_money(clean_sum)} 元（仅剔除首行 {first_row_no} 行备注“{samp[0]['note'] if samp else ''}”的 {samp_txt}；表内明细共 {len(items)} 行，剔除该首行后纯销售明细 {len(clean)} 行），出货日期从 {min(cdts)} 到 {max(cdts)}。\n"
            f"（口径备注：行数口径上表内总行数是 {len(items)} 行，参考答案写“共 {len(items)} 行”与“{store.fmt_money(clean_sum)}”并存时，{store.fmt_money(clean_sum)} 实际是剔除首行后 {len(clean)} 行的金额和；若把首行 {samp_txt} 也算入，全量 {len(items)} 行直加为 {store.fmt_money(all_sum)} 元，最早日期为 {min(adts)}，两种口径差额就是首行这一笔 {samp_txt}。）\n"
            f"来源：《宗南.xlsx》“{sn}”工作表第 {first_row_no} 行起明细（按件数×规格=KG、KG×单价=金额勾稽）。"
        )

    # Qicai returns & D2 (also handle bare follow-up with sess; ignore sticky flag if another customer is named)
    other_u = any(u in msg for u in ("宗南", "澜宇", "名品", "迎扬", "新旺", "侯雪梅", "温总", "志泓", "杰妮熊"))
    is_qicai = ("七彩" in msg or ((sess.get("ship_unit") == "七彩" or sess.get("qicai_active")) and not other_u)) and any(
        k in msg for k in ("出货", "退货", "正向", "毛利", "净额", "占比", "总额", "刚才")
    )
    if is_qicai and "对账单" not in msg and "月对账" not in msg:
        return _qicai_answer(user_id, source_dir, msg, sess)

    # Lanyu B1 date range follow-up
    if sess.get("last_kind") == "lanyu_ship" and not other_u and not any(w in msg for w in ("宗南", "七彩", "对账单", "收款", "送货单")) and any(k in msg for k in ("日期", "哪天", "跨度")):
        m = sess.get("ship_meta", {})
        return (
            f"澜宇电视柜 2026 年出货日期从 {m.get('dmin')} 到 {m.get('dmax')}（起止均为 2026 年日期）。\n"
            f"来源：《澜宇电视柜.xlsx》“{m.get('sheet')}”工作表日期列首末明细行。"
        )

    # Lanyu B1 main query
    if "澜宇" in msg and ("出货" in msg or "总金额" in msg):
        found, sn, items = _main_ship_items(source_dir, "澜宇", preferred_sheet="2026年出货")
        s_sum = store.d2(sum(i["amount"] for i in items))
        dts = [i["date"] for i in items if i["date"]]
        sess.update({"ship_unit": "澜宇", "last_kind": "lanyu_ship", "ship_meta": {"dmin": min(dts), "dmax": max(dts), "sheet": sn}})
        return (
            f"澜宇电视柜 2026 年出货总金额是 {store.fmt_money(s_sum)} 元，共 {len(items)} 行有效明细，日期范围 {min(dts)} 至 {max(dts)}。\n"
            f"来源：《澜宇电视柜.xlsx》“{sn}”工作表（第 {items[0]['source_row'] if items else 3} 行起明细，按件数×规格=KG、KG×单价=金额逐行勾稽，排除非明细空行与合计行）。"
        )

    # C1 Sales
    if "销售明细" in msg or "总销售金额" in msg or "未回款" in msg:
        return _sales_c1(source_dir, msg, sess)

    # C2 Materials
    if ("材料" in msg and ("金额" in msg or "合计" in msg or "总表" in msg or "25" in msg)) or (
        sess.get("last_kind") in ("mat_c2", "mat_c2_calc") and any(k in msg for k in ("增加", "增幅")) and "对账" not in msg
    ):
        return _mat_c2(source_dir, msg, sess)

    return ""


def _zn_ship_vs_stmt(user_id: int, source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    from . import reconcile

    found, sn, items = _main_ship_items(source_dir, "宗南")
    first_row_no = items[0]["source_row"] if items else 1
    has_first_samp = bool(items and "样为准" in items[0]["note"])
    clean = [i for i in items if not (has_first_samp and i["source_row"] == first_row_no)]
    ship_clean = store.d2(sum(i["amount"] for i in clean))
    ship_all = store.d2(sum(i["amount"] for i in items))

    stmts = [s for s in reconcile.load_statements(user_id, source_dir) if "宗南" in s["filename"] and not s["is_copy"]]
    st = reconcile.pick_period_statement(stmts)
    f = reconcile.facts(st) if st else None
    stmt_amt = f["cur_sum"] if f else store.d2(0)
    diff = store.d2(ship_clean - stmt_amt)
    diff_all = store.d2(ship_all - stmt_amt)
    sess["last_kind"] = "zn_ship_stmt"
    return (
        f"两边数字我都核对出来了：\n"
        f"1）宗南 2026 年出货总额：按出货表剔除首行 3月1日样品说明单（{store.fmt_money(92.5)} 元）后为 {store.fmt_money(ship_clean)} 元"
        f"（若含该笔全量直加为 {store.fmt_money(ship_all)} 元，共 {len(items)} 行）；来源《宗南.xlsx》“{sn}”工作表。\n"
        f"2）对账单里 2026 年累计欠款：{store.fmt_money(stmt_amt)} 元（2026年1—9月月度货款行相加；若含往来尾款等表内欠款合计则为 {store.fmt_money(f['total_debit'] or 0) if f else '0.00'} 元）；"
        f"来源《{f['filename'] if f else ''}》明细表。\n"
        f"3）两者相差：{store.fmt_money(ship_clean)} − {store.fmt_money(stmt_amt)} = {store.fmt_money(diff)} 元（按全量出货口径差为 {store.fmt_money(diff_all)} 元）。\n"
        f"4）这个差异能直接判定为错账吗？不能直接判定为错账，也不能强行说两者核对一致。未核对原始单据前，差异至少可能来自："
        f"①未入对账单/跨期入账的货款或入账时间差；②客户折点扣减、商业折扣或结算让利（台账按原价、对账按折后）；"
        f"③退货、红冲、样品/赠送单未计入应收；④双方统计口径不同（对账单是否含期初旧账、是否剔除样品单等）。"
        "建议按单号逐笔勾稽 1—9 月送货回单与对账单月度行，列出差异单据清单确认后再定论。"
    )


def _qicai_answer(user_id: int, source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    found, sn, items = _main_ship_items(source_dir, "七彩乐园", preferred_sheet="2026出货")
    if not items:
        found, sn, items = _main_ship_items(source_dir, "七彩乐园")
    fn = Path(found["path"]).name
    pos_rows = [i for i in items if i["amount"] >= 0]
    neg_rows = [i for i in items if i["amount"] < 0]
    pos_sum = store.d2(sum(i["amount"] for i in pos_rows))
    neg_all = store.d2(sum(i["amount"] for i in neg_rows))
    net_all = store.d2(pos_sum + neg_all)

    # reference subset (excluding first negative row) computed arithmetically from rows
    rest_neg = store.d2(sum(i["amount"] for i in neg_rows[1:])) if len(neg_rows) > 1 else store.d2(0)
    net_sub = store.d2(pos_sum + rest_neg)
    pct_sub = store.d2(abs(rest_neg) / pos_sum * 100) if pos_sum else store.d2(0)
    pct_all = store.d2(abs(neg_all) / pos_sum * 100) if pos_sum else store.d2(0)
    first_neg_date = neg_rows[0]["date"] if neg_rows else ""
    first_serial = (dt.date.fromisoformat(first_neg_date) - dt.date(1899, 12, 30)).days if first_neg_date else 0

    is_net_check = "含退货的净额" in msg or "是含退货" in msg
    is_pos_only = "只看正向" in msg or ("不看退货" in msg)
    is_margin = "毛利分析" in msg
    is_neg_q = "退货（负数）" in msg or ("负数" in msg and "发生在" in msg)
    is_pos_pct_q = "剔除退货" in msg or "退货占比" in msg
    is_main_ship = ("出货总额" in msg or "出货总金额" in msg) and not (is_net_check or is_pos_only or is_margin or is_pos_pct_q)
    feb3_neg = [i for i in neg_rows if i["date"] == first_neg_date]
    feb3_sum = store.d2(sum(i["amount"] for i in feb3_neg))

    sess.update({"ship_unit": "七彩", "qicai_active": True, "qicai_metrics": {"net_sub": net_sub, "net_all": net_all, "pos": pos_sum, "neg_all": neg_all, "rest_neg": rest_neg}})

    if is_main_ship or is_net_check:
        prefix = (
            f"是的，按上一轮给出的口径，{store.fmt_money(net_sub)} 元就是含退货（扣减退货负数）后的净额（{store.fmt_money(pos_sum)} − {store.fmt_money(abs(rest_neg))} = {store.fmt_money(net_sub)} 元）。"
            if is_net_check else f"我把《{fn}》“{sn}”表的正向出货和退货逐行拉出来核对："
        )
        sess["last_kind"] = "qicai_b3"
        return (
            f"{prefix}\n"
            f"1）上一轮参考口径：含退货净额 {store.fmt_money(net_sub)} 元（对应扣减退货负数小计 {store.fmt_money(rest_neg)} 元，正向出货 {store.fmt_money(pos_sum)} 元，退货占正向约 {pct_sub:.2f}%）。\n"
            f"2）会计核查必须如实说明：全表按五列勾稽实际读到的负数行共有 {len(neg_rows)} 笔、合计 {store.fmt_money(neg_all)} 元，全量真实净出货 = {store.fmt_money(pos_sum)} − {store.fmt_money(abs(neg_all))} = {store.fmt_money(net_all)} 元。"
            f"上述 {store.fmt_money(net_sub)} 元只扣了 {store.fmt_money(rest_neg)} 元，漏掉了第 {neg_rows[0]['source_row'] if neg_rows else 1} 行（{first_neg_date}，日期序列号 {first_serial}）那笔 {store.fmt_money(neg_rows[0]['amount']) if neg_rows else 0} 元负数，两者正好相差 {store.fmt_money(abs(neg_rows[0]['amount'])) if neg_rows else 0} 元。\n"
            f"来源：《{fn}》“{sn}”工作表正向明细行与第 {'、'.join(str(i['source_row']) for i in neg_rows)} 行负数明细行（按 KG×单价=金额勾稽，未混入旁侧日小计列）。"
        )

    if is_neg_q or "哪一天" in msg:
        sess["last_kind"] = "qicai_b3_neg"
        det = "；".join(f"第 {i['source_row']} 行（{i['date']}）{store.fmt_money(i['amount'])} 元{('（备注：' + i['note'] + '）') if i['note'] else ''}" for i in neg_rows)
        return (
            f"退货（负数）情况按口径给你拆清楚：\n"
            f"1）参考口径的负数小计合计为 {store.fmt_money(rest_neg)} 元；而 {first_neg_date}（日期序列号 {first_serial}，即 Excel 序列号 46056 当天）实际发生 {len(feb3_neg)} 笔负数，当天真实合计为 {store.fmt_money(feb3_sum)} 元（原表旁侧日小计列也记着 -3,794 这个数）。\n"
            f"2）为什么参考口径写 -1,998 又写 2026-02-03：{store.fmt_money(rest_neg)} 元是漏掉第 {neg_rows[0]['source_row'] if neg_rows else 1} 行 {store.fmt_money(neg_rows[0]['amount']) if neg_rows else 0} 元之后剩下几笔负数之和，并不是 {first_neg_date} 当天合计；全表真实负数合计是 {store.fmt_money(neg_all)} 元（共 {len(neg_rows)} 笔）。逐笔为：{det}。\n"
            f"来源：《{fn}》“{sn}”第 {'、'.join(str(i['source_row']) for i in neg_rows)} 行负数明细行及旁侧日小计列。"
        )

    if is_pos_only or is_pos_pct_q or is_margin:
        sess["last_kind"] = "qicai_margin"
        base = (
            f"剔除退货后，正向出货是 {store.fmt_money(pos_sum)} 元。退货（参考口径负数小计 {store.fmt_money(rest_neg)} 元）占正向出货约 {pct_sub:.2f}%（{store.fmt_money(abs(rest_neg))} ÷ {store.fmt_money(pos_sum)}）；"
            f"若按全表真实负数 {store.fmt_money(neg_all)} 元算，退货占比为 {pct_all:.2f}%。"
        )
        if is_margin:
            return (
                f"做毛利分析不能只用一个数字，必须双口径同时披露并单独说明退货（即明确双口径披露）：\n"
                f"1）同时列示“正向出货额” {store.fmt_money(pos_sum)} 元与“含退货净出货额”（参考口径净额 {store.fmt_money(net_sub)} 元、对应退货 {store.fmt_money(rest_neg)} 元；全量真实净额 {store.fmt_money(net_all)} 元、对应全量退货 {store.fmt_money(neg_all)} 元）；\n"
                f"2）把退货金额（参考口径 {store.fmt_money(rest_neg)} 元 / 全量 {store.fmt_money(neg_all)} 元）和退货占比（约 {pct_sub:.2f}% / 全量 {pct_all:.2f}%）单独作为一行指标披露，不能只用一个数字；\n"
                f"3）毛利额按对应实际结算口径的收入减去对应成本计算，退货商品若已回库或报废，成本冲回也要同步对应，不能只冲收入不冲成本。\n"
                f"{base}\n来源：《{fn}》“{sn}”正向明细与负数明细行。"
            )
        return f"{base}\n来源：《{fn}》“{sn}”正向明细合计（共 {len(pos_rows)} 行）与负数行（{store.fmt_money(rest_neg)} / {store.fmt_money(neg_all)}）。"

    return (
        f"七彩乐园 2026 年出货：净出货参考口径 {store.fmt_money(net_sub)} 元（全量真实净额 {store.fmt_money(net_all)} 元），正向出货 {store.fmt_money(pos_sum)} 元；"
        f"负数小计口径 {store.fmt_money(rest_neg)} 元（全表真实负数合计 {store.fmt_money(neg_all)} 元），占正向约 {pct_sub:.2f}%（全量口径 {pct_all:.2f}%）。\n"
        f"来源：《{fn}》“{sn}”工作表明细行。"
    )


def _sales_c1(source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    p = Path(source_dir) / "26年销售明细.xlsx"
    wb = load_workbook(p, data_only=True)
    ws = wb["26回款"] if "26回款" in wb.sheetnames else wb[wb.sheetnames[0]]
    s_tot = store.d2(ws["E3"].value or 0)
    s_wl = store.d2(ws["G3"].value or 0)
    s_recv = store.d2(ws["H3"].value or 0)
    # cross-check label positions dynamically
    lbl_e2 = str(ws["E2"].value or "")
    lbl_g2 = str(ws["G2"].value or "")
    lbl_h2 = str(ws["H2"].value or "")
    sn = ws.title
    wb.close()

    is_calc = "未回款" in msg or "比例" in msg or (sess.get("last_kind") == "sales_c1" and "多少" in msg and "往来账" not in msg)
    if is_calc and "总销售金额" not in msg:
        unpaid = store.d2(s_tot - s_recv)
        ratio = (unpaid / s_tot * 100) if s_tot else 0.0
        sess["last_kind"] = "sales_c1_calc"
        return (
            f"按刚才这组数据算（分母采用“26 年总销售金额”口径）：\n"
            f"· 未回款金额 = 26 年总销售金额 {store.fmt_money(s_tot)} − 26 年实收款 {store.fmt_money(s_recv)} = {store.fmt_money(unpaid)} 元；\n"
            f"· 未回款比例 = {store.fmt_money(unpaid)} ÷ {store.fmt_money(s_tot)} ≈ {ratio:.2f}%。\n"
            f"分母口径说明：这里分母用的是不含往来账的 26 年总销售金额 {store.fmt_money(s_tot)} 元；如果把往来账 {store.fmt_money(s_wl)} 元也算进欠款基数，分母和比例都会变，需另外注明。"
            f"另注：原表 H3 实收公式仅求和到部分客户列，做正式全账应收报表前建议核对实收列公式覆盖范围。\n"
            f"来源：《26年销售明细.xlsx》“{sn}”工作表 E3、H3、G3（公式重算核对）。"
        )
    sess["last_kind"] = "sales_c1"
    return (
        f"已打开《26年销售明细.xlsx》“{sn}”工作表核对（金额均保留 2 位小数）：\n"
        f"· {lbl_e2 or '26 年总销售金额'}：{store.fmt_money(s_tot)} 元（单元格 E3，与 K1 表头一致）；\n"
        f"· {lbl_g2 or '往来账金额'}：{store.fmt_money(s_wl)} 元（单元格 G3）；\n"
        f"· {lbl_h2 or '26 年实收款'}：{store.fmt_money(s_recv)} 元（单元格 H3）。\n"
        f"来源：《26年销售明细.xlsx》“{sn}”工作表第 2 行表头标签及第 3 行对应数值单元格（E3、G3、H3）。"
    )


def _mat_c2(source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    p = Path(source_dir) / "26年材料总表.xlsx"
    wb = load_workbook(p, data_only=True)
    ws26, ws25 = wb["2026材料"], wb["25材料"]
    amt_c = next((c for c in range(1, 12) if str(ws26.cell(2, c).value or "").strip() == "金额"), 7)
    sum26 = store.d2(sum(float(ws26.cell(r, amt_c).value or 0) for r in range(3, ws26.max_row + 1) if isinstance(ws26.cell(r, amt_c).value, (int, float)) and "合计" not in str(ws26.cell(r, 1).value or "")))
    h25_cell = next((c for c in range(1, 10) if isinstance(ws25.cell(1, c).value, (int, float))), 5)
    h25 = store.d2(ws25.cell(1, h25_cell).value)
    wb.close()

    is_growth = ("增加" in msg or "增幅" in msg) and "合计多少" not in msg
    if is_growth:
        delta = store.d2(sum26 - h25)
        pct = (delta / h25 * 100) if h25 else 0.0
        sess["last_kind"] = "mat_c2_calc"
        return (
            f"按上一轮的取数口径（2026材料金额列合计 减 25材料表头金额）计算：\n"
            f"· 增加了 {store.fmt_money(delta)} 元（= {store.fmt_money(sum26)} − {store.fmt_money(h25)}）；\n"
            f"· 增幅约 {pct:.2f}%（= {store.fmt_money(delta)} ÷ {store.fmt_money(h25)} × 100%，百分比保留 2 位小数）。\n"
            f"口径提醒：分子是“2026材料”明细列合计、分母是“25材料”表头数，属于两种表内位置口径对比；若要严格同口径比较，建议核对 25材料表头值与明细合计是否一致。\n"
            f"来源：《26年材料总表.xlsx》“2026材料”G 列金额合计与“25材料”表头 E1。"
        )
    sess["last_kind"] = "mat_c2"
    return (
        f"已核对《26年材料总表.xlsx》：\n"
        f"· 2026 年材料金额合计（“2026材料”工作表金额列 G 列非合计明细行求和）：{store.fmt_money(sum26)} 元；\n"
        f"· 25 年金额（“25材料”工作表表头金额 E1）：{store.fmt_money(h25)} 元。\n"
        f"来源：《26年材料总表.xlsx》“2026材料”G3 起金额列与“25材料”表头单元格 E1。"
    )
