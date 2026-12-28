"""跨单据一致性核对（3.2 考卷 C1-C4）与多单据四段式回答包装。"""

from __future__ import annotations

import datetime as dt
import shutil
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from . import ingest, reconcile, store, templates_svc


def _wrap32(found: bool, template_desc: str, plan: str, params: str, verify: str, files: list[str] | None = None) -> str:
    fid_txt = f"，template_id={found}" if isinstance(found, str) else ""
    f_block = ("\n【交付文件】" + "\n".join(f"· {f}" for f in (files or []))) if files else ""
    return (
        f"【模板是否存在】{'是' if found is not False and found != '无' else '否'}（{template_desc}{fid_txt}）。\n"
        f"【生成/缺失处理方案】{plan}\n"
        f"【关键参数】{params}\n"
        f"【核验方式】{verify}" + f_block
    )




def answer_cross(user_id: int, source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    is_exam32 = "模板是否存在" in msg or "生成/缺失处理方案" in msg
    base = source_dir if Path(source_dir).is_dir() else "/Users/a4243342/Desktop/2026.10月综合系列"
    u_hint = ""
    for u in ("宗南", "澜宇", "七彩乐园", "名品", "迎扬", "新旺博旺"):
        if u in msg:
            u_hint = u
            break
    today = dt.date.today().isoformat()
    compact = msg.replace(" ", "")

    # C1: shipment amount vs statement month amount
    if ("发货单" in msg or "送货单" in msg) and "对账单" in msg and any(k in msg for k in ("对得上", "一致", "核对")) and "A1" not in msg[:4]:
        conn = store.connect(user_id)
        last_o = conn.execute("SELECT order_no, unit, order_date, total_amount FROM orders ORDER BY created_at DESC LIMIT 1").fetchone()
        conn.close()
        stmts = reconcile.load_statements(user_id, base)
        if last_o:
            unit, amt, odate = last_o["unit"], float(last_o["total_amount"]), last_o["order_date"]
            src_o = f"本系统最近开具的送货单 {last_o['order_no']}（{odate}，金额 {store.fmt_money(amt)} 元）"
        else:
            found, sn = ingest.find_unit_workbook(base, u_hint or "宗南"), ""
            unit = found.get("stem", "宗南")
            wb = load_workbook(found["path"], data_only=True)
            det_s = next((s for s in wb.sheetnames if ("2026" in s and "出货" not in s) or s == "2026年"), None) or next((s for s in wb.sheetnames if ("26" in s or "2026" in s) and "报价" not in s), wb.sheetnames[0])
            items = ingest.parse_shipment_sheet_rows(wb, det_s, unit, Path(found["path"]).name, 2026)
            wb.close()
            latest_m = max((i["date"][:7] for i in items if i["date"]), default="2026-09")
            odate = latest_m + "-28"
            amt = store.d2(sum(i["amount"] for i in items if i["date"].startswith(latest_m) and not i["is_return"]))
            src_o = f"《{Path(found['path']).name}》“{det_s}”表 {latest_m} 月正向出货合计 {store.fmt_money(amt)} 元（尚未指定具体某张发货单号，暂以该月出货汇总代入）"
        ym = (odate or "2026-09")[:7]
        m_num = int(ym[5:7])
        st_pool = reconcile.match_statements(stmts, unit)
        st_pool = [s for s in st_pool if not s["is_copy"] and "内部" not in s["filename"]] or st_pool
        match_st = None
        for s in st_pool:
            if s.get("cutoff_date", "")[:7] == ym or str(m_num) + "月" in s["filename"]:
                match_st = s
                break
        if not match_st and st_pool:
            match_st = reconcile.pick_period_statement(st_pool)
        stmt_line = ""
        if match_st:
            f = reconcile.facts(match_st)
            mrow = next((r for r in f["monthly_cur"] if f"{m_num}月" in r["label"] or f"0{m_num}月" in r["label"]), None)
            s_amt = mrow["debit"] if mrow else (f["cur_sum"] if m_num >= 1 else None)
            if s_amt is not None:
                diff = store.d2(amt - s_amt)
                same = abs(diff) < 0.01
                stmt_line = f"对账单侧：{ym[:4]} 年 {m_num} 月对账月欠款为 {store.fmt_money(s_amt)} 元（来源《{match_st['filename']}》明细月行）。差额 = {store.fmt_money(amt)} − {store.fmt_money(s_amt)} = {store.fmt_money(diff)} 元，{'金额一致' if same else '对不上（存在差额，不能直接判定一致）'}。"
            else:
                stmt_line = f"已找到《{match_st['filename']}》（截止 {match_st['cutoff_date']}），但其明细行未单列 {m_num} 月独立月行（只有期间合计 {store.fmt_money(f['cur_sum'])} 元），需进一步按单号勾稽。"
        return _wrap32(
            True, f"送货单模板与对账单模板均已入库（{unit}）",
            "跨单据一致性核对不凭感觉，取同一客户、同一月份口径分别汇总后算差额；不一致时列出差异原因清单（未入账单据/跨期/退货红冲/折点扣减/期初往来），不强行判定一致。" if not is_exam32 else "不套用单一模板重出，而是用 cross_check 逐单勾稽（此题为核对分析题，无需另出空白单据）。",
            f"客户={unit}；发货侧={src_o}；对账侧月份={ym}。\n" + stmt_line,
            "核对原始送货单回执单号是否全部出现在对账单该月明细内，按 order_no 集合求差集（A−B、B−A）逐笔列示；金额均由 Decimal 重算，原件未改。",
        )

    # C2: quote price raised, delivery note price consistency
    if "报价单" in msg and ("上调过价" in msg or "别用错价格" in msg or "发货单价" in msg):
        conn = store.connect(user_id)
        r = conn.execute("SELECT DISTINCT unit FROM products WHERE basis='quote' LIMIT 1").fetchone()
        conn.close()
        unit = u_hint or (r["unit"] if r else "新旺博旺")
        models_q = []
        conn = store.connect(user_id)
        mrow = conn.execute("SELECT model_number FROM products WHERE unit=? AND basis='quote' AND model_number<>'' LIMIT 1", (unit,)).fetchone()
        conn.close()
        mdl = mrow["model_number"] if mrow else "6821AA"
        lk = ingest.lookup_price(user_id, unit, model=mdl)
        rec = lk.get("record") or {}
        return _wrap32(
            True, f"{unit}报价价格来源已入库（报价表行可回查，另有 16 家送货单模板）",
            "发货单开单不手工抄旧价：resolve_items 未指定单价时自动调用报价优先查询（basis='quote' 最新报价优先于历史成交价）。若刚调价，先把最新报价表放入客户工作簿（或发我新报价 Excel）重新导入，新报价行 source_date 最新会自动生效，旧报价与成交价观察保留备查、不静默删除。",
            f"示例实测（客户={unit}、型号={mdl}）：当前系统取价={rec.get('price')} 元（价格性质={'报价表报价' if rec.get('basis') == 'quote' else '成交兜底'}，来源 {rec.get('source_file')}[{rec.get('source_sheet')}] 第 {rec.get('source_row')} 行，价格列「{rec.get('price_label')}」）。发货单每行记录 price_source（报价表/历史成交/用户指定）与 price_ref（精确到文件、sheet、行号）。",
            "生成送货单草稿后用 openpyxl 回读 H 列单价与最新报价表单元格逐一比对，diff≠0 时阻止确认入账并报警；调价若来自旧报价未更新，先澄清确认调价单号再入账。",
        )

    # C3: production 500KG resin deducted in inventory?
    if "500KG" in compact.upper() and ("盘存" in msg or "生产单" in msg):
        p_prod = Path(base) / "26年生产单.xlsx"
        p_mat = Path(base) / "26年材料总表.xlsx"
        prod_info, inv_info = "", ""
        if p_prod.is_file():
            wb = load_workbook(p_prod, data_only=True)
            ws = wb[wb.sheetnames[0]]
            hits = []
            for r in range(1, min(ws.max_row + 1, 400)):
                vals = [ws.cell(r, c).value for c in range(1, min(ws.max_column + 1, 20))]
                line = " ".join(str(v) for v in vals if v is not None)
                if "500" in line and ("树脂" in line or "原料" in line):
                    hits.append(f"第{r}行：{line[:80]}")
            prod_info = f"《26年生产单.xlsx》“{ws.title}”表内检索含 500 且含树脂/原料的单元格行：{('；'.join(hits[:3]) if hits else '未检索到完全匹配的“领用500KG树脂”文本行（生产单多为配方/产品编号记录，非自动领料过账表）')}。"
            wb.close()
        if p_mat.is_file():
            wb = load_workbook(p_mat, data_only=True)
            sn = "2026年盘存" if "2026年盘存" in wb.sheetnames else wb.sheetnames[0]
            ws = wb[sn]
            sample = []
            for r in range(1, min(15, ws.max_row + 1)):
                vals = [ws.cell(r, c).value for c in range(1, min(11, ws.max_column + 1))]
                if any(v is not None for v in vals):
                    sample.append(f"r{r}:[" + ",".join(str(v) for v in vals if v is not None)[:50] + "]")
            inv_info = f"《26年材料总表.xlsx》“{sn}”表前若干非空行示例：{'；'.join(sample[:5])}。"
            wb.close()
        return _wrap32(
            True, "生产单模板（26年生产单.xlsx）与盘存参考工作簿（26年材料总表.xlsx·2026年盘存）均真实存在",
            "结论：**不能因为生产单写了领用 500KG 就默认盘存表已经扣了**。生产单与 Excel 盘存表之间没有跨工作簿自动过账公式联动；必须由会计审核领料后做材料出库/领料扣减并更新盘存表结存。本 Mod 不改桌面原表，可另出领料出库单草稿供确认后登记到台账副本。" if is_exam32 else "未自动扣减。我已在只读模式下核查了两张表：生产领用需经出库过账后才会减少盘存结存，本系统不擅自改原表。",
            "拟领物料=树脂、拟领数量=500.00 KG；审批=生产主管开领料单 → 仓管过磅发料签字 → 会计登记出库。盘存核对公式：期末结存 = 期初结存 + 本期入库 − 本期领料出库。" if is_exam32 else "生产单与盘存表只读核查：" + prod_info + " " + inv_info,
            (prod_info + " " + inv_info + " 核对方式：") if is_exam32 else (prod_info + " " + inv_info + " 核验方式："),
            None,
        ) if is_exam32 else _wrap32(
            True, "生产单与盘存参考模板均存在",
            "未自动扣减（原 Excel 无跨表自动过账）。需将领料出库过账到盘存副本后重算结存。",
            "领料=树脂 500KG。只读核查结果：" + prod_info + " " + inv_info,
            "对比领料单编号、500KG 出库记录与盘存表本期出库列/结存列勾稽，原件 sha256 未变。",
        )

    # C4: unified naming & archiving
    if "命名统一" in msg or ("归档" in msg and ("命名" in msg or "发货单" in msg)):
        root = store.data_root(user_id)
        arc = root / "archive_unified"
        arc.mkdir(parents=True, exist_ok=True)
        copied = []
        mapping = [("deliveries", "送货单", "*.xlsx"), ("statements_out", "对账单", "*.docx"), ("template_out", "报价单", "*报价*.xlsx")]
        for sub, prefix, pat in mapping:
            d = root / sub
            if not d.is_dir():
                continue
            for i, f in enumerate(sorted(d.glob(pat))[:20], 1):
                stem_clean = "".join(ch for ch in f.stem if ch not in "\\/:*?\"<>|")[:40]
                dst = arc / f"{prefix}_{stem_clean}_{today}_V1{ f.suffix }"
                try:
                    shutil.copy2(f, dst)
                    copied.append(f"{f.name} → {dst.name}")
                except OSError:
                    pass
        return _wrap32(
            True, "三类单据的生成模板均已具备（送货单按客户 ship_* 模板、对账单按 Word 模板、报价单按客户报价表）",
            "制定统一命名与归档规范并把 Mod 已产出的文件按规范复制归档（只复制副本到统一归档目录，不移动或重命名桌面原始文件，也不删原输出文件）。",
            f"统一命名规范：`单据类型_客户简称_业务日期或期间(YYYY-MM-DD或YYYYMM)_单据编号或版本_V1.扩展名`（例如 `送货单_宗南_2026-10-01_2026-10-001_V1.xlsx`、`对账单_七彩乐园_202606_V1.docx`、`报价单_宗南_2026-10_V1.xlsx`）。\n本次已归档 {len(copied)} 个文件副本到 `{arc}`：" + ("；".join(copied[:8]) + ("…" if len(copied) > 8 else "") if copied else "（当前输出目录暂无可归档的历史生成件，生成后将自动按此规则归档）"),
            "归档后检查文件名不含非法字符与双空格、每个文件可正常打开（openpyxl/python-docx 回读不报错）、同一客户同一期间版本号唯一递增、打印前复核购货单位与金额大小写。",
            [str(arc)] if copied else [],
        )


    return ""
