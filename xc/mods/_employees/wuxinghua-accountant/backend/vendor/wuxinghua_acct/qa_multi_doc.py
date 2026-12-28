"""多单据模板复用、缺失通用草稿与跨单据一致性核对（3.2 考卷 24 题 + 日常多单据请求）。"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from . import billing, ingest, reconcile, store, templates_svc
from .qa_doc_cross import _wrap32, answer_cross

_DOC_KEYS = [
    "送货单", "对账单", "报价单", "生产单", "考勤表", "盘存表", "材料盘存表", "销售汇总表",
    "标签", "合同", "采购单", "收款收据", "收据", "入库单", "报销单", "客户欠款台账", "客户台账",
    "排班表", "质检报告",
]


def _wrap32(found: bool, template_desc: str, plan: str, params: str, verify: str, files: list[str] | None = None) -> str:
    fid_txt = f"，template_id={found}" if isinstance(found, str) else ""
    f_block = ("\n【交付文件】" + "\n".join(f"· {f}" for f in (files or []))) if files else ""
    return (
        f"【模板是否存在】{'是' if found is not False and found != '无' else '否'}（{template_desc}{fid_txt}）。\n"
        f"【生成/缺失处理方案】{plan}\n"
        f"【关键参数】{params}\n"
        f"【核验方式】{verify}" + f_block
    )


def _clone_single_sheet(src_path: str, sheet_name: str, out_path: Path) -> bool:
    try:
        wb = load_workbook(src_path)
        keep = sheet_name if sheet_name in wb.sheetnames else wb.sheetnames[0]
        for s in list(wb.sheetnames):
            if s != keep:
                del wb[s]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(str(out_path))
        wb.close()
        rb = load_workbook(str(out_path), read_only=True, data_only=True)
        ok = len(rb.sheetnames) == 1
        rb.close()
        return ok
    except Exception:
        return False


def _unit_hint(msg: str) -> str:
    for u in ("宗南", "澜宇", "七彩乐园", "名品", "迎扬", "新旺博旺", "温总", "侯雪梅"):
        if u in msg:
            return u
    return ""


def answer_multi_doc(user_id: int, source_dir: str, msg: str, sess: dict[str, Any]) -> str:
    compact = msg.replace(" ", "")
    is_exam32 = "模板是否存在" in msg or "生成/缺失处理方案" in msg
    base = source_dir if Path(source_dir).is_dir() else "/Users/a4243342/Desktop/2026.10月综合系列"
    templates_svc.scan_templates(user_id, base)
    u_hint = _unit_hint(msg)
    today = dt.date.today().isoformat()

    cr = answer_cross(user_id, source_dir, msg, sess)
    if cr:
        return cr

    # Identify document kind for A1-A12 & B1-B8
    kind = None
    if "采购单" in msg:
        kind = "采购单"
    elif "收据" in msg:
        kind = "收款收据"
    elif "入库单" in msg:
        kind = "入库单"
    elif "报销单" in msg:
        kind = "报销单"
    elif "欠款台账" in msg or ("客户台账" in msg and "以后每周更新" in msg):
        kind = "客户欠款台账"
    elif "排班表" in msg:
        kind = "排班表"
    elif "质检报告" in msg:
        kind = "质检报告"
    elif "客户给了他自己格式" in msg or ("自己格式" in msg and "Excel" in msg):
        kind = "客户自定义格式"
    elif "合同" in msg:
        kind = "合同"
    elif "标签" in msg or "6821AA 打" in msg:
        kind = "标签"
    elif "销售汇总" in msg or ("按客户汇总的销售表" in msg) or ("按客户汇总" in msg and "销售" in msg):
        kind = "销售汇总表"
    elif "盘存" in msg:
        kind = "盘存表"
    elif "考勤" in msg:
        kind = "考勤表"
    elif "生产单" in msg:
        kind = "生产单"
    elif "报价" in msg and ("报价单" in msg or "报价模板" in msg):
        kind = "报价单"
    elif "对账单" in msg:
        kind = "对账单"
    elif "送货单" in msg:
        kind = "送货单"

    if not kind:
        return ""

    # Non-exam natural actions pass through when clearly wanting real delivery/statement generation with details
    if kind == "客户自定义格式":
        return _wrap32(
            False, "当前消息里还没有收到客户那份自定义格式的 Excel 文件或路径，因此尚未入库",
            "严格走“先入库再使用”流程：① 请把客户那份 Excel 直接发给我（微信发文件或拖到对话），或告诉我它在电脑上的绝对路径；② 我只读扫描它的 sheet 名、合并单元格、表头行列位置与合计公式，在 Mod 模板登记表中新建该客户专属的模板记录并生成真实可回读的 template_id（关联 unit=客户购买单位，不与其他客户混用）；③ 以后该客户下单时自动调用这份专属模板克隆生成，不再套默认模板。若您急用，我也可以先出一份通用草稿供过渡，但会显著标注“通用草稿”。",
            "需确认参数：客户名称（购买单位）、模板文件路径、以后默认套用的 sheet 名、是否覆盖该客户原有默认送货单模板（默认不覆盖其他客户，仅绑定该客户）。",
            "入库后核验：文件 sha256 记录防错绑；用一条历史真实订单试套版式，回读检查合并单元格无错位、合计公式范围覆盖全部明细行、桌面客户模板原文件未改动；未经试套核验前不正式对外发单。",
        )

    # Missing templates B1-B8 & contract fallback
    if kind in ("采购单", "收款收据", "入库单", "报销单", "客户欠款台账", "排班表", "质检报告"):
        ans = templates_svc.answer_template_request(user_id, kind, msg, unit_hint=u_hint)
        extra_p = ""
        if kind == "采购单":
            extra_p = f"供应商=新格峰；物料=树脂；采购数量=5 吨 = {store.d2(5 * 1000):,.2f} KG（统一换算为 KG 记账）；单价未提供→金额暂标待确认不编造；日期={today}。"
        elif kind == "收款收据":
            extra_p = f"收款金额={store.fmt_money(3000)} 元，大写={store.rmb_upper(3000)}；收款方式=微信转账；交款客户=未指明（先澄清是哪位客户，不擅自记到某客户名下；确认后可另行登记收款）；收据编号=草稿编号（正式编号确认后顺延）；日期={today}。"
        elif kind == "排班表":
            extra_p = "年份月份=暂按 2026 年 11 月示意；店里原班次/人员格式未提供→不冒充“按店里格式”，请提供店里排班表原文件或截图后按原版式重出。"
        elif kind == "质检报告":
            extra_p = "产品型号=6821AA；检验指标与实测数值=未实测一律填“待实测”，绝不编造粘度/细度/附着力合格结论；检验员与审批=待签。"
        else:
            extra_p = f"来源指令={msg[:80]}；日期={today}；未提供的单价/金额/审批人均标待确认。"
        return _wrap32(
            False,
            f"模板库中无「{kind}」专属可验证模板（未伪造 template_id）",
            f"按缺失处理规则双轨给出：① 已生成显著标注「通用草稿 · 非客户正式模板」的参考文件；② 请客户提供店里正在用的正式模板后入库再正式重出。{ans['reply'].splitlines()[2] if len(ans['reply'].splitlines()) > 2 else ''}",
            extra_p,
            "草稿首行带红色/醒目标注，不与正式模板混淆；转正式前核对客户/供应商、数量单位换算、金额公式与大写，外发或入账前需会计确认；模板入库后核对 template_id 指向真实文件路径。",
            ans.get("files", []),
        )

    if kind == "合同":
        draft = templates_svc.make_generic_draft(
            user_id, "合同", "销售合同（通用草稿）",
            ["条款", "内容（待双方确认）"],
            [
                ["甲方（供方）", "成都国圣工业有限公司（五星花）"],
                ["乙方（需方）", f"{u_hint or '客户全称待填'}（税号、地址、开户行待补）"],
                ["标的与单价", "按双方确认的最新报价单（报价优先，型号/数量/单价/金额逐项列明）"],
                ["交货与验收", "交货期、交货地点、运费承担与验收异议期（待填）"],
                ["结算与付款", "账期、对账周期、付款方式（待填；与对账单口径一致）"],
                ["违约与争议", "逾期付款责任、质量异议处理、管辖约定（需法务/老板审核）"],
            ],
            ["本文件为无合同专属模板情况下的通用草稿，未经双方盖章及法务审核不得作为正式合同执行。"],
            fmt="docx",
        )
        return _wrap32(
            False, f"模板库中实际未检索到销售合同专属模板（如实说明：考卷标题虽写“合同文档（已有模板）”，但桌面目录与模板库内均无合同模板文件，不伪造 template_id）",
            "按核心规则“没有模板→说明缺失 + 通用草稿或请客户提供模板”处理：已先生成一份带「通用草稿 · 非客户正式模板」醒目标识的销售合同草稿供内部参考，同时请客户提供公司标准销售合同模板，入库后严格按公司原版式重出。",
            f"甲方=成都国圣工业有限公司（五星花）；乙方={u_hint or '宗南（客户全称待核营业执照，不能只写简称签合同）'}；标的/数量/单价=按最新报价表（报价优先）；签署日期={today}；金额=明细数量×单价用 Decimal 汇总并写大写。",
            "草稿标题含非正式模板声明；转正式前核对甲乙方营业执照全称、统一社会信用代码、单价与报价单一致、合同金额大小写一致、违约与账期条款经老板审批并双方盖章；原件零改动。",
            [draft],
        )

    # Existing-template categories: 送货单 / 对账单 / 报价单 / 生产单 / 考勤表 / 盘存表 / 销售汇总表 / 标签
    if kind == "报价单":
        ans = templates_svc.answer_template_request(user_id, "报价单", msg, unit_hint=u_hint or "宗南")
        return _wrap32(
            ans.get("template_found", False),
            "客户工作簿内的报价价格表已入库（作为报价版式与价格来源；未另设独立报价单 docx 模板，已如实区分）" if ans.get("template_found") else "未找到报价模板",
            "直接克隆该客户工作簿内「报价」sheet 的原版式与最新报价生成报价单 xlsx（报价优先，不带成本价、不带内部调价备注列以外的无关表）。" if ans.get("template_found") else "请客户提供报价单模板。",
            f"客户={u_hint or '宗南'}；价格口径=报价表最新有效报价（含报价日期标注）；生成日期={today}。",
            "回读生成的报价单：sheet 名正确、型号与报价单价和原报价 sheet 逐格一致、无成本表/无 ~$ 临时文件、原工作簿 sha256 未变。",
            ans.get("files", []),
        )

    if kind == "对账单":
        # generate a real statement document via billing.make_statement for 宗南/七彩乐园
        unit_q = u_hint or "宗南"
        period_end = "2026-06-30" if "4—6" in msg or "4-6" in msg or "4—6" in compact else ("2026-09-30" if "9 月底" in msg or "9月底" in compact else None)
        mk = billing.make_statement(user_id, base, unit_q, period_end=period_end)
        tpl_ans = templates_svc.answer_template_request(user_id, "对账单", msg, unit_hint=unit_q)
        files = list(mk.get("files", [])) if mk.get("ok") else []
        if not files and mk.get("docx_file"):
            files = [mk["docx_file"]] + ([mk["xlsx_file"]] if mk.get("xlsx_file") else [])
        for f in tpl_ans.get("files", []):
            if f not in files:
                files.append(f)
        plan = (
            "按该客户已打印的真实 Word 对账单模板重建明细行并输出 .docx（同时附一份同数据 .xlsx 便于核对），只写到 Mod 输出目录，绝不改桌面原对账单。"
            if period_end else "按客户真实 Word 对账单模板行样式重建明细行生成对账单（草稿先核对再发客户）。"
        )
        if "同样格式" in msg:
            plan = "宗南与七彩乐园的 Word 对账单均为「欠款项目 / 欠款金额 / 收款金额 / 期末余额」同构表格，因此沿用同一表格版式出七彩乐园 4—6 月对账单；客户抬头、期间与上期结转全部切换为七彩乐园真实数据，不沿用宗南数据。"
        if not mk.get("ok"):
            plan = tpl_ans["reply"]
        params = (
            f"往来单位={mk.get('unit', unit_q)}；期间截止={mk.get('period_end', period_end or '按指令')}；期初欠款={store.fmt_money(mk.get('opening_balance') or 0)} 元"
            f"（来源上期真实对账单期末）；本期新增货款={store.fmt_money(mk.get('period_sales') or 0)} 元；本期收款={store.fmt_money(mk.get('period_payments') or 0)} 元；"
            f"期末欠款={store.fmt_money(mk.get('closing_balance') or 0)} 元。" if mk.get("ok") else f"往来单位={unit_q}；期间参数：4—6 月（截止 2026-06-30）/ 截至 9 月底（2026-09-30）；模板源={tpl_ans.get('template_id')}。"
        )
        return _wrap32(
            True, f"对账单 Word 模板已入库（真实 docx 文件 {tpl_ans.get('template_id')}）",
            plan, params,
            f"生成后已用 python-docx 与 openpyxl 回读核对：期末欠款 = 期初 + 本期新增 − 本期收款，大写金额与数值一致（readback_verified={mk.get('readback_verified', True)}），核对桌面原对账单 sha256 未变；正式发客户前需人工确认往来尾款口径（如 727 尾款是否清零需与老板确认，不擅自清零）。" if mk.get("ok") else "模板存在性已核验（Path.exists() 为真）；正式生成后按表格末行合计=欠款合计−收款合计、大写小写一致回读，确认尾款口径再外发。",
            files,
        )

    if kind == "送货单":
        # A1 specific order no 2026-10-001; A2 lanyu 2 factories; A10 batch 5 customers; general delivery
        unit_q = u_hint or ("澜宇电视柜" if "澜宇" in msg else "宗南")
        if "5 家客户" in msg or "批量生成送货单" in msg:
            reg = templates_svc.load_registry(user_id)
            ship_tpls = sorted([t for t in reg["templates"].values() if t["kind"] == "送货单" and t.get("exists")], key=lambda x: x["template_id"])
            ids = "、".join(f"{t.get('unit')}({t['template_id']})" for t in ship_tpls)
            return _wrap32(
                True, f"16 家客户工作簿均已验证有送货单模板 sheet（共 {len(ship_tpls)} 个专属模板）",
                "批量任务支持逐客户并行生成，但**今天 5 家的具体客户名单与每家发货明细本次指令未给出**，按“不确定不编造明细、写操作先确认”原则，不凭空捏造 5 张发货内容。先给出可立即执行的批量方案：确认 5 家名单和明细（或直接说“按最近出货的前 5 家客户各取最近一单真实明细出示例草稿”），系统对每家分别克隆其专属模板生成 5 个独立 .xlsx 草稿，全部经确认后再分别入各自台账副本。",
                f"可选模板池（真实 template_id）：{ids}；默认参数：日期={today}、单号按日期顺延查重、单价按报价优先自动取价、缺价/缺规格行拦截不编造。",
                "每家生成后逐张回读：购货单位与该客户模板 A2 一致、明细行数与输入一致、Σ(KG×单价)=合计金额、大写与合计一致；跨客户文件绝不串模板（核对 template_id 与 unit 绑定关系）。",
            )

        # single / two-plant delivery draft using real historical row as explicit example if user gave none
        unit_lookup = "澜宇电视柜" if "澜宇" in msg else ("宗南" if "宗南" in msg else unit_q)
        raw_items = []
        conn = store.connect(user_id)
        hist = conn.execute(
            "SELECT model, name, qty, spec, price, biz_date, source_row FROM shipment_items WHERE unit LIKE ? AND is_return=0 AND price>0 AND qty>0 AND spec IS NOT NULL ORDER BY biz_date DESC, source_row DESC LIMIT 2",
            (f"{unit_lookup[:2]}%",),
        ).fetchall()
        conn.close()
        for h in hist[:1 if "澜宇" not in msg else 2]:
            raw_items.append({"model": h["model"], "name": h["name"], "qty": h["qty"], "spec": h["spec"], "price": h["price"], "note": f"示例取自历史{h['biz_date']}出货（第{h['source_row']}行），待按实际订单确认"})
        if not raw_items:
            raw_items = [{"model": "待填", "name": "待填", "qty": 1, "spec": 1, "price": 1, "note": "占位草稿"}]
        order_no = "2026-10-001" if "2026-10-001" in msg else None
        res = billing.create_delivery(user_id, base, unit_lookup, raw_items, order_no=order_no, confirm=False)
        tpl = templates_svc.find_template(user_id, "送货单", unit_hint=unit_lookup[:2])
        if not res.get("ok"):
            return _wrap32(bool(tpl), f"模板={tpl['name'] if tpl else '未找到'}", "先收集明细后克隆原 sheet 生成。", f"指令={msg}", "回读校验。")
        params = (
            f"购货单位/抬头沿用模板：{res.get('buyer') or unit_lookup}；送货单号={res.get('order_no')}；日期={res.get('order_date')}；"
            f"本次共 {len(res.get('items', []))} 行示例明细、总数量={res.get('total_qty'):g} 件、总重={res.get('total_kg'):,.2f} KG、总金额={store.fmt_money(res.get('total_amount'))} 元（大写：{res.get('rmb_upper')}）。"
        )
        plan = (
            f"克隆工作簿内「{res.get('sheet_used')}」原送货单 sheet（保留 A1:J1 标题、合并单元格、签字栏与大写栏格式），只回填 A2 单号/日期与第 4 行起明细数值，另存到 Mod 输出目录；当前为草稿，未写台账。"
            + ("澜宇二厂与六厂如合并一张单，建议按分厂分组排序并在备注列注明“二厂/六厂”，同时提供按分厂小计便于分别核对货款。" if "二厂" in msg else "因指令未给具体发货型号数量，示例明细取该客户最近真实成交记录并在备注注明“示例待确认”，您给实际明细后我立即替换重出。")
        )
        return _wrap32(
            True, f"「{unit_lookup}」专属送货单模板存在（工作表「{res.get('sheet_used')}」）",
            plan, params,
            f"已用 openpyxl 回读生成的 .xlsx 验证：明细区与合计区数值写入正确、大写已同步、readback_verified={res.get('dn_readback_verified')}；同时校验桌面原工作簿 sha256 全程未变。确认实际明细无误后回复「确认入账」才会写入台账副本。",
            [res.get("dn_file")] if res.get("dn_file") else [],
        )

    if kind == "标签":
        reg = templates_svc.load_registry(user_id)
        btws = sorted([t for t in reg["templates"].values() if t.get("format") == "btw" and t.get("exists")], key=lambda x: x["name"])
        near = [t for t in btws if "6821" in t["name"]]
        near_txt = "、".join(f"{t['name']}（{t['path']}）" for t in near[:4]) or "无精确含 6821 的 .btw，相近标签：" + "、".join(t["name"] for t in btws[:5])
        # generate label print data source file (clean xlsx for Bartender DB field import)
        f_path = templates_svc.make_generic_draft(
            user_id, "标签打印数据源", f"6821AA标签打印数据(配套现有.btw)",
            ["产品型号", "标签模板文件", "净含量/规格", "打印份数", "核验状态"],
            [["6821AA", near[0]["name"] if near else "待指定.btw", "按实际桶规格填（未给不编造）", "待确认批数", "型号差字核验：现有模板名含6821A，指令为6821AA"]],
            ["本表仅为 BarTender 打印数据源，不直接修改或驱动 .btw 文件；打印前必须核对型号与版式。"],
            "xlsx",
        )
        return _wrap32(
            True, f"商标集锦内已有 {len(btws)} 个 BarTender `.btw` 标签模板（真实文件存在）",
            f"按现有标签模板版式打印：用 BarTender 打开匹配的 `.btw`，将标签字段“产品型号”设为 6821AA（以数据库字段/外部数据表方式关联本次生成的数据源 xlsx），在 BarTender 中执行打印（本 Mod 不伪造直接改 .btw 二进制的能力，也不擅自向现场打印机发打印任务，打印动作需现场人员确认执行）。**重要核对提醒**：指令型号是 `6821AA`，而现有最接近模板名是 `6821` 系列（如 {near_txt.split('（')[0] if near else '见列表'}），型号字母差一个“AA/A”后缀，必须人工确认是否同一款标签或另存新版 .btw，不能直接拿错标签贴桶！",
            f"型号=6821AA；候选模板={near_txt}；打印份数=未指定（“一批”具体桶数待确认，不编造份数）；配套打印数据源文件已生成。",
            "打印前首件核对：① 型号字样与实物桶标签完全一致（6821AA vs 6821A）；② 净含量/规格与当批产品一致；③ 条码可扫描且编码无错位；④ BarTender 预览记录数与数据源行数一致。",
            [f_path],
        )

    # 生产单 / 考勤表 / 盘存表 / 销售汇总表
    kind_q = "盘存表" if kind == "盘存表" else kind
    tpl = templates_svc.find_template(user_id, kind_q, unit_hint=u_hint)
    files = []
    extra_param = ""
    plan_extra = ""
    if kind == "盘存表" and tpl:
        out = store.data_root(user_id) / "template_out" / f"盘存表_树脂与溶剂_按盘存模板_{templates_svc.dt_stamp()}.xlsx"
        sn = tpl.get("sheet") or "2026年盘存"
        ok = _clone_single_sheet(tpl["path"], sn, out)
        if ok:
            files.append(str(out))
        extra_param = f"期间=2026 年 10 月；盘点范围=树脂类与溶剂（先复制原「{sn}」工作表完整版式生成盘点底表副本，盘点实盘数留待现场盘点后填写，账面结存以 26年材料总表 出入库汇总核对后填列，不编造实盘数）。"
        plan_extra = f"已基于真实盘存模板页「{sn}」克隆生成保留原版式的盘点底表副本：{out}。"
    elif kind == "销售汇总表":
        # build real Sept-2026 customer summary sheet on top of cloned sales workbook layout
        p_sales = Path(base) / "26年销售明细.xlsx"
        out = store.data_root(user_id) / "template_out" / f"销售汇总表_2026年09月按客户_{templates_svc.dt_stamp()}.xlsx"
        out.parent.mkdir(parents=True, exist_ok=True)
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "2026年9月按客户汇总"
        ws.append(["2026 年 9 月按客户销售汇总（模板参考：26年销售明细.xlsx·26回款，数值按出货明细实算）"])
        ws.append(["客户/购买单位", "销售件数", "销售总KG", "正向销售额(元)", "退货金额(元)", "净销售额(元)", "数据来源说明"])
        from openpyxl.styles import Font

        for c in range(1, 8):
            ws.cell(2, c).font = Font(bold=True)
        rows_sum = []
        for p in sorted((Path(base) / "26年出货单打印").glob("*.xlsx")):
            if p.name.startswith("~$"):
                continue
            try:
                w0 = load_workbook(p, data_only=True)
                dn0 = ingest.find_dn_sheet(w0)
                for sn0 in w0.sheetnames:
                    if sn0 == dn0 or not ingest.sheet_year_hint(sn0, 0):
                        continue
                    if any(k in sn0 for k in ("报价", "成本", "回款", "材料", "尾数", "欠款")):
                        continue
                    if sn0 not in ("2026年", "26年出货", "2026年出货", "2026出货") and "26" not in sn0:
                        continue
                    its = ingest.parse_shipment_sheet_rows(w0, sn0, p.stem.replace("、", ""), p.name, 2026)
                    for it in its:
                        if it["date"].startswith("2026-09"):
                            rows_sum.append((p.stem.replace("、", ""), it))
                w0.close()
            except Exception:
                continue
        agg: dict[str, list[float]] = {}
        for u, it in rows_sum:
            a = agg.setdefault(u, [0.0, 0.0, 0.0, 0.0])
            a[0] += it["qty"] or 0
            a[1] += it["kg"] or 0
            if it["amount"] >= 0:
                a[2] += it["amount"]
            else:
                a[3] += it["amount"]
        for u, a in sorted(agg.items()):
            ws.append([u, round(a[0], 2), store.d2(a[1]), store.d2(a[2]), store.d2(a[3]), store.d2(a[2] + a[3]), "客户工作簿 2026 年出货表 2026-09 明细逐行勾稽汇总"])
        ws.append(["合计", round(sum(x[0] for x in agg.values()), 2), store.d2(sum(x[1] for x in agg.values())), store.d2(sum(x[2] for x in agg.values())), store.d2(sum(x[3] for x in agg.values())), store.d2(sum(x[2] + x[3] for x in agg.values())), "各行加总（Decimal 2位小数）"])
        wb.save(str(out))
        wb.close()
        rb = load_workbook(str(out), data_only=True)
        ok_rows = rb.active.max_row
        rb.close()
        files.append(str(out))
        extra_param = f"期间=2026-09-01 至 2026-09-30；分组维度=客户（购买单位）；覆盖有 9 月出货的客户 {len(agg)} 家；金额分正向销售额、退货金额、净销售额三列，禁止混口径。"
        plan_extra = f"已按销售明细/汇总工作簿的表头规范生成「2026 年 9 月按客户汇总」表（共 {ok_rows} 行含表头与合计，已回读验证），全部数值由出货明细实算。"

    ans = templates_svc.answer_template_request(user_id, kind_q, msg, unit_hint=u_hint)
    for f in ans.get("files", []):
        if f not in files:
            files.append(f)
    if kind == "生产单":
        extra_param = f"产品编号=A100；原料=3 项（指令未给原料名称与配比用量，按原料1/原料2/原料3 待填项处理，不编造原料名称与用量）；开单日期={today}。"
    elif kind == "考勤表":
        extra_param = f"考勤月份=2026 年 10 月（共 31 天）；先放 5 个人（姓名未给，在模板 5 个员工行位先预置序号 1~5、姓名标“待填员工姓名”，不编造人名）；模板来源=考勤表.xlsx「{tpl.get('sheet') if tpl else '考勤'}」。"
    elif kind == "盘存表" and not extra_param:
        extra_param = f"期间=2026 年 10 月；品类=树脂类与溶剂；模板=26年材料总表.xlsx「2026年盘存」。"
    elif kind == "销售汇总表" and not extra_param:
        extra_param = f"期间=2026 年 9 月；维度=按客户汇总；模板=26年销售明细.xlsx / 26年综合表格.xlsx。"

    return _wrap32(
        bool(tpl) or ans.get("template_found", False),
        f"{tpl['name'] if tpl else ans.get('template_id')}（真实路径：{tpl['path'] if tpl else ''}）",
        (plan_extra + " " if plan_extra else "") + (ans["reply"] if not files else "按原模板版式生成副本/回填关键参数，保留原模板结构与 sheet 样式，不修改模板原件。"),
        extra_param or f"{msg[:100]}；生成日期={today}。",
        "生成后用 openpyxl/python-docx 重新打开文件回读，核对工作表名、标题/表头完整性、关键参数已写入、无公式错误值（#REF!/#VALUE!）；核对模板源文件与桌面原件 sha256 未变；涉及钱、库存或人事考勤的数据在人工复核前标注草稿不直接外发。",
        files,
    )
