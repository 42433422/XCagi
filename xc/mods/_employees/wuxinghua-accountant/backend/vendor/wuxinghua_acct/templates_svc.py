"""多单据模板库注册与按模板生成 / 缺失通用草稿（严格遵循 3.2 规则）。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import docx
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from . import ingest, store

BIZ_DOC_TYPES = [
    "送货单", "对账单", "报价单", "生产单", "考勤表", "盘存表", "材料盘存表",
    "销售汇总表", "标签", "合同", "合同文档", "采购单", "收据", "收款收据",
    "入库单", "报销单", "客户台账", "客户欠款台账", "排班表", "质检报告",
]


def _registry_path(user_id: int) -> Path:
    return store.data_root(user_id) / "template_registry.json"


def load_registry(user_id: int) -> dict[str, Any]:
    p = _registry_path(user_id)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    return {"templates": {}}


def save_registry(user_id: int, reg: dict[str, Any]) -> None:
    _registry_path(user_id).write_text(json.dumps(reg, ensure_ascii=False, indent=1), encoding="utf-8")


def scan_templates(user_id: int, source_dir: str | None = None, extra_dirs: list[str] | None = None) -> dict[str, Any]:
    base = Path(source_dir or store.get_kv(user_id, "source_dir", "") or "")
    reg = load_registry(user_id)
    tpls: dict[str, Any] = reg.get("templates", {})

    def put(tid: str, kind: str, name: str, path: str, fmt: str, sheet: str = "", extra: dict | None = None):
        tpls[tid] = {
            "template_id": tid, "kind": kind, "name": name, "path": path, "format": fmt,
            "sheet": sheet, "exists": Path(path).is_file(), "verified_source": True,
            **(extra or {}),
        }

    if base and base.is_dir():
        ship_dir = base / "26年出货单打印" if (base / "26年出货单打印").is_dir() else base
        for p in sorted(ship_dir.glob("*.xlsx")):
            if p.name.startswith("~$"):
                continue
            try:
                wb = load_workbook(p, read_only=True, data_only=True)
                dn = ingest.find_dn_sheet(wb)
                unit_stem = p.stem
                if dn:
                    put(f"ship_{unit_stem}", "送货单", f"{unit_stem}送货单模板", str(p), "xlsx_sheet", dn, {"unit": unit_stem})
                for sn in wb.sheetnames:
                    if "报价" in sn and "成本" not in sn:
                        put(f"quote_price_{unit_stem}", "报价价格参考表", f"{unit_stem}报价价格表（非正式报价单排版）", str(p), "xlsx_sheet", sn, {"unit": unit_stem})
                wb.close()
            except Exception:
                pass
        stmt_dir = base / "26已打印对账单" if (base / "26已打印对账单").is_dir() else base
        for p in sorted(stmt_dir.glob("*.docx")):
            if p.name.startswith("~$"):
                continue
            key = p.stem.replace(" ", "")[:24]
            put(f"stmt_{key}", "对账单", p.name, str(p), "docx", "", {"raw_statement": True})

        # top-level workbooks as format templates
        top_map = [
            ("26年生产单.xlsx", "生产单", "prod_order"),
            ("考勤表.xlsx", "考勤表", "attendance"),
            ("26年材料总表.xlsx", "材料/盘存参考工作簿", "materials"),
            ("26年销售明细.xlsx", "销售明细/汇总参考工作簿", "sales"),
            ("26年综合表格.xlsx", "销售综合表模板", "sales_sum"),
        ]
        for fname, kind, code in top_map:
            fp = base / fname
            if fp.is_file():
                sheet = ""
                try:
                    wb = load_workbook(fp, read_only=True)
                    if kind == "材料/盘存参考工作簿":
                        sheet = next((s for s in wb.sheetnames if "盘存" in s), wb.sheetnames[0])
                    else:
                        sheet = wb.sheetnames[0]
                    wb.close()
                except Exception:
                    pass
                put(f"{code}_tpl", kind, fname, str(fp), "xlsx", sheet)

    # .btw label templates stored in 商标集锦 under source_dir
    label_dirs = [base / "商标集锦", base / "标签模板"] if base and base.is_dir() else []
    for ed in label_dirs + [Path(x).expanduser() for x in (extra_dirs or [])]:
        ep = Path(ed).expanduser()
        if not ep.is_dir():
            continue
        for f in ep.rglob("*"):
            if f.name.startswith("~$") or not f.is_file():
                continue
            suf = f.suffix.lower()
            if suf == ".btw":
                put(f"btw_{f.stem}", "标签", f.name, str(f), "btw")
            elif suf in (".docx", ".xlsx") and ed not in label_dirs:
                if "报价表" in f.name or "参考表" in f.name or "价格表" in f.name:
                    continue
                kind = next((k for k in BIZ_DOC_TYPES if k in f.stem), "其他模板")
                put(f"ext_{kind}_{f.stem[:20]}", kind, f.name, str(f), suf.lstrip("."))

    reg["templates"] = tpls
    save_registry(user_id, reg)
    kinds = {}
    for t in tpls.values():
        if t.get("exists"):
            kinds[t["kind"]] = kinds.get(t["kind"], 0) + 1
    return {"ok": True, "total_templates": sum(1 for t in tpls.values() if t.get("exists")), "by_kind": kinds}


def find_template(user_id: int, kind: str, unit_hint: str = "") -> dict[str, Any] | None:
    reg = load_registry(user_id)
    cands = []
    has_standalone_quote = any(t.get("exists") and t["kind"] == "报价单" for t in reg.get("templates", {}).values())
    for t in reg.get("templates", {}).values():
        if not t.get("exists"):
            continue
        k = t["kind"]
        matched = False
        if kind in k or k in kind:
            matched = True
        if "盘存" in kind and "盘存" in k:
            matched = True
        if kind == "销售汇总表" and k in ("销售综合表模板", "销售明细/汇总参考工作簿"):
            matched = True
        if kind == "标签" and k in ("标签", "标签模板"):
            matched = True
        if kind == "报价单" and k == "报价价格参考表":
            matched = True
        if not matched:
            continue
        if kind == "报价单":
            if k not in ("报价单", "报价价格参考表"):
                continue
            if k == "报价价格参考表" and (has_standalone_quote or not unit_hint or unit_hint[:2] not in (t.get("unit") or "")):
                continue
        score = 1
        if "副本" in t.get("name", "") or "副本" in Path(t.get("path", "")).stem:
            score -= 3
        if k == "报价价格参考表":
            score = 5
        if unit_hint and unit_hint[:2] in (t.get("unit") or t["name"]):
            score = 10 if k != "报价价格参考表" else 6
        if t["format"] in ("xlsx", "docx", "btw"):
            score += 1
        cands.append((score, t))
    if not cands:
        return None
    cands.sort(key=lambda x: -x[0])
    return cands[0][1]


def make_generic_draft(user_id: int, kind: str, title: str, headers: list[str], rows: list[list[Any]], note_lines: list[str], fmt: str = "xlsx") -> str:
    out_dir = store.data_root(user_id) / "drafts_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = dt_stamp()
    safe = ingest.clean_model(title)[:40] or kind
    if fmt == "docx":
        p = out_dir / f"{kind}_通用草稿_{safe}_{ts}.docx"
        doc = docx.Document()
        doc.add_heading(f"{title}（通用草稿 · 非客户正式模板）", 0)
        for line in note_lines:
            doc.add_paragraph(line)
        tbl = doc.add_table(rows=1, cols=len(headers))
        tbl.style = "Table Grid"
        for i, h in enumerate(headers):
            tbl.rows[0].cells[i].text = str(h)
        for r in rows:
            cells = tbl.add_row().cells
            for i, v in enumerate(r):
                cells[i].text = str(v)
        doc.add_paragraph("重要声明：本文件为未套用客户专属模板的通用草稿，不得声称与客户正式模板版式一致；请客户提供正式模板并入库后重新按模板生成。")
        doc.save(str(p))
        return str(p)
    p = out_dir / f"{kind}_通用草稿_{safe}_{ts}.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "通用草稿"
    ws.append([f"{title}（通用草稿 · 非客户正式模板）"])
    ws.cell(1, 1).font = Font(bold=True, size=13, color="C00000")
    ws.append(["说明：模板库中无该单据的已验证正式模板，本表仅为通用草稿。请客户提供正式模板后入库重出，不得伪造 template_id。"])
    for n in note_lines:
        ws.append([n])
    ws.append([])
    hr_row = ws.max_row + 1
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        ws.cell(hr_row, c).font = Font(bold=True)
        ws.cell(hr_row, c).fill = PatternFill("solid", fgColor="FCE4D6")
        ws.column_dimensions[chr(64 + c) if c <= 26 else "A"].width = 20
    for r in rows:
        ws.append(r)
    wb.save(str(p))
    wb.close()
    return str(p)


def dt_stamp() -> str:
    import datetime as dt

    return dt.datetime.now().strftime("%Y%m%d_%H%M%S")


def answer_template_request(user_id: int, kind: str, message: str, unit_hint: str = "") -> dict[str, Any]:
    """Return structured reply text + optional generated file for one 单据 request."""
    scan = store.get_kv(user_id, "tpl_scanned_dir", "")
    reg_info = load_registry(user_id)
    if not reg_info.get("templates"):
        scan_templates(user_id)

    tpl = find_template(user_id, kind, unit_hint)
    is_delivery = kind == "送货单"
    is_statement = kind == "对账单"
    is_quote_sheet_fallback = bool(tpl and tpl.get("kind") == "报价价格参考表" and kind == "报价单")

    common_notes = [
        "统一口径：客户（购货单位/往来单位）、单据日期与期间、单价口径（报价优先、成交兜底、是否折点）、数量单位（件与KG换算）必须四者一致，跨单据核对先统一口径。",
        "命名与归档建议：「单据类型_客户简称_期间或单号_版本.xlsx/docx」统一归档到该单据专用文件夹，打印前核对购货单位、单号、金额大小写与签字栏，保留导出回执与核验记录。",
    ]

    if tpl:
        # 模板存在
        lines = [
            f"【模板判断】模板库中存在可用「{kind}」相关模板：{tpl['name']}（来源文件：{tpl['path']}" + (f"，工作表 {tpl['sheet']}" if tpl.get("sheet") else "") + f"，template_id={tpl['template_id']}，已验证文件真实存在）。",
        ]
        files: list[str] = []
        if is_quote_sheet_fallback:
            # clone the workbook and keep only the quote sheet in a clean deliverable copy (original untouched)
            out_dir = store.data_root(user_id) / "template_out"
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / f"{unit_hint or tpl.get('unit', '客户')}_报价单_按报价表生成_{dt_stamp()}.xlsx"
            wb = load_workbook(tpl["path"])
            keep = tpl.get("sheet") or next((s for s in wb.sheetnames if "报价" in s and "成本" not in s), wb.sheetnames[0])
            for s in list(wb.sheetnames):
                if s != keep:
                    del wb[s]
            wb.save(dst)
            wb.close()
            lines = [
                f"【模板判断】模板库中有报价版式与价格来源可用：客户工作簿内报价表「{keep}」（文件：{tpl['path']}，template_id={tpl['template_id']}，真实存在；注：未另存独立报价单 docx 模板，此处按该客户「报价」sheet 原版式与价格生成，不伪造独立模板）。",
                f"【生成方案】已克隆「{keep}」报价表原 sheet 版式与报价价格生成报价单文件：{dst}（仅保留报价工作表，不混入出货/回款/成本表；桌面原工作簿未改动）。",
                f"【关键参数】客户={unit_hint or tpl.get('unit')}；价格来源=报价表原值（报价优先、不混入成本价）；生成日期={__import__('datetime').date.today().isoformat()}。",
                "【核验方式】回读报价单 sheet 名与行数、型号与单价和原报价 sheet 逐行一致，确认无成本价列混入、原工作簿 sha256 未变后交付。",
            ]
            return {"ok": True, "template_found": True, "template_id": tpl["template_id"], "reply": "\n".join(lines), "files": [str(dst)]}
        if kind == "生产单" or kind == "考勤表":
            # actually fill a clean copy from the real template workbook layout via openpyxl copying
            p_src = Path(tpl["path"])
            out_dir = store.data_root(user_id) / "template_out"
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / f"{kind}_按模板生成_{dt_stamp()}.xlsx"
            shutil.copy2(p_src, dst)
            lines.append(f"已复制原模板工作簿生成文件副本：{dst}（保留原表版式与既有 sheet，明细数据未编造，待补实际生产/考勤明细后再回填对应单元格）。")
            files.append(str(dst))
        lines.extend([
            f"【生成方案】{'直接克隆该客户工作簿内的送货单原 sheet 版式并回填单元格' if is_delivery else ('按该 Word 对账单真实表格行样式重建明细行' if is_statement else '在原模板工作簿副本上回填数据，不改模板结构') }，输出新文件到 Mod 专属输出目录（不改桌面原件）。",
            f"【关键参数】购货/往来单位={unit_hint or '按指令指定'}；模板源={tpl['name']}；{message[:120]}；金额由系统用 Decimal 计算（件数×规格KG=总KG、总KG×单价=金额），大写与合计同步写入数值。",
            "【核验方式】生成后用程序回读文件（data_only=True 核对数量、单价、金额、合计与大写），核对 sheet 名、合并单元格/签字栏完整、桌面原文件 sha256 未变，再交付。",
        ])
        return {"ok": True, "template_found": True, "template_id": tpl["template_id"], "reply": "\n".join(lines), "files": files}

    # 模板缺失 -> 绝不伪造 template_id，提供明确标注的通用草稿或请客户给模板
    draft_files = []
    if kind in ("采购单", "收据", "收款收据", "入库单", "报销单", "客户欠款台账", "排班表", "质检报告"):
        schema_map = {
            "采购单": (["供应商", "品名/型号", "数量", "单位", "单价", "金额", "到货日期", "备注"], [["（待填供应商，如指令提及新格峰则填新格峰）", "树脂（按指令品名）", "按指令数量（吨需换算KG标注）", "KG", "待确认单价", "数量×单价", "待填", "通用草稿"]]),
            "收款收据": (["收据编号", "交款单位/客户", "收款金额", "大写", "收款方式", "收款日期", "经手人"], [["DRAFT-001（草稿编号）", "按客户确认", "按实收金额", "代码生成大写", "微信转账", "以实际到账日期为准", "待签"]]),
            "入库单": (["入库日期", "材料名称/型号", "供应商", "数量", "单位/规格", "单价", "金额", "经办人"], [["待填", "按到货单填写", "按送货单位填写", "待填", "KG/桶", "待核价", "数量×单价", "待签"]]),
            "报销单": (["报销人", "日期", "费用项目", "金额", "票据张数", "事由", "审批人"], [["待填", "按实际票据", "差旅/交通/住宿等", "按合规票据汇总", "待填", "出差事由待补", "需负责人审批"]]),
            "客户欠款台账": (["客户（购买单位）", "期初欠款", "本期新增货款", "本期收款", "期末欠款", "口径说明", "更新日期"], [["客户A（示例行）", "0.00", "0.00", "0.00", "期初+新增-收款", "含/不含往年尾款需注明", "每周固定日更新"]]),
            "排班表": (["日期", "班次", "早班人员", "中班人员", "夜班人员", "备注"], [["第1周日期（待按店里班次规则填）", "通用三班倒示意", "待填", "待填", "待填", "未取得店里原格式，仅为通用草稿"]]),
            "质检报告": (["产品型号", "检验项目", "标准指标", "实测结果", "判定", "检验员/日期"], [[str(unit_hint or "型号待填"), "外观/粘度/细度/附着力（示意项目）", "按执行标准填", "未实测，不编造数值", "待实测后判定", "待签"]]),
        }
        hdrs, sample = schema_map[kind]
        lines_note = [
            f"单据类型：{kind}；来源需求：{message[:120]}。",
            "风险与审批：涉及欠款、收款、质检结论或价格的字段，未拿到实测/实收凭证前一律标“待确认”，不编造数字；外发客户前需老板/会计复核签字。",
            "核验方式：核对编号唯一、借贷/数量×单价公式、大写小写一致、审批签字齐全，再盖公章或发送。",
        ] + common_notes
        df = make_generic_draft(user_id, kind, f"{kind}通用草稿", hdrs, sample, lines_note, "xlsx")
        draft_files.append(df)
    elif kind == "标签":
        # 检查是否有 .btw 模板
        btw_reg = [t for t in load_registry(user_id)["templates"].values() if t.get("format") == "btw" and t.get("exists")]
        if btw_reg:
            lines = [
                "【模板判断】模板库中已有标签打印模板（BarTender .btw）：" + "、".join(t["name"] for t in btw_reg[:5]) + "（真实存在）。",
                "【方案】按现有标签模板替换产品型号、名称、规格、净重与批次字段，交给现场 TSC 打印机打印；本会计 Mod 只生成打印数据源，不直接驱动 BarTender .btw 排版修改。",
                "【核验】打印首张贴标核对型号、净含量与条码可读性。",
            ]
            return {"ok": True, "template_found": True, "reply": "\n".join(lines), "files": []}
        draft_files = []

    if draft_files:
        reply_lines = [
            f"【模板判断】模板库中未发现已入库、可验证的「{kind}」专属模板（不存在可用 template_id，不会编造 template_id）。",
            "【缺失处理】按规则给出两个选项：① 先出一份明确标注「通用草稿 · 非客户正式模板」的草稿文件供参考；② 请客户提供店里正在使用的正式模板文件（xlsx/docx），我把它登记进模板库后再按原版式正式生成。",
            f"本次已生成带显著“通用草稿”标识的参考文件：{draft_files[0]}",
            f"【关键参数】{message[:140]}；" + common_notes[0],
            f"【核验方式】草稿首页已写明非正式模板声明；正式重出后回读核对客户、日期、数量单价金额与合计，确认与客户模板版式一致后才发客户。",
        ]
        return {"ok": True, "template_found": False, "reply": "\n".join(reply_lines), "files": draft_files}

    # default: explain missing & parameters without file (or offer 通用草稿说明)
    special_param = ""
    if "合同" in kind:
        special_param = "合同需双方主体全称（甲方成都国圣工业有限公司、乙方客户全称）、税号/地址、产品明细单价、交货期、付款账期、违约责任与争议管辖条款；目前模板库无合同模板，请客户提供标准合同模板或法务版本后入库。"
    else:
        special_param = f"请客户提供「{kind}」正式模板文件（.xlsx/.docx），提供后我会扫描结构并登记到模板库再按原格式生成；若急需内部参考，可吩咐我“出一份{kind}通用草稿”。"
    lines = [
        f"【模板判断】模板库中当前没有可验证的「{kind}」专属模板（不伪造 template_id）。",
        f"【缺失处理与关键参数】{special_param}" + f"本次指令参数：{message[:120]}。",
        "【核验方式】模板入库后核对来源路径与文件存在性，生成后回读关键字段与金额，确保与客户模板版式一致。",
    ] + common_notes[:1]
    return {"ok": True, "template_found": False, "reply": "\n".join(lines), "files": draft_files}
