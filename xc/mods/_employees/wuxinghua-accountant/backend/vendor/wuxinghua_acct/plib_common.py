"""产品库共享统计与价格汇总 Excel 导出工具。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook

from . import ingest, store, templates_svc


def _stats(user_id: int) -> dict[str, Any]:
    conn = store.connect(user_id)
    try:
        one = lambda q, *a: conn.execute(q, a).fetchone()[0]
        return {
            "total": one("SELECT COUNT(*) FROM products"),
            "quote": one("SELECT COUNT(*) FROM products WHERE basis='quote'"),
            "deal": one("SELECT COUNT(*) FROM products WHERE basis='deal'"),
            "units": one("SELECT COUNT(DISTINCT unit) FROM products"),
            "quote_units": one("SELECT COUNT(DISTINCT unit) FROM products WHERE basis='quote'"),
            "ship": one("SELECT COUNT(*) FROM shipment_items"),
            "returns": one("SELECT COUNT(*) FROM shipment_items WHERE is_return=1"),
            "no_model_obs": one("SELECT COUNT(*) FROM products WHERE model_number=''"),
            "no_model_dedup": one("SELECT COUNT(*) FROM (SELECT DISTINCT unit, name, COALESCE(specification,-1) FROM products WHERE model_number='')"),
            "anom_year": one("SELECT COUNT(*) FROM shipment_items WHERE anomaly LIKE '%含2026年日期%' OR anomaly LIKE '%含2025年日期%'"),
        }
    finally:
        conn.close()


def ensure_imported(user_id: int, source_dir: str, force: bool = False) -> dict[str, Any]:
    last = store.get_kv(user_id, "last_import_report", None)
    s = _stats(user_id)
    if force or not last or s["total"] == 0:
        rep = ingest.import_directory(user_id, source_dir)
        templates_svc.scan_templates(user_id, source_dir)
        return rep
    return last


def export_price_summary(user_id: int) -> str:
    out = store.data_root(user_id) / "多客户产品价格汇总_2026.xlsx"
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "客户汇总"
    ws1.append(["客户/购买单位(unit)", "报价记录数", "成交观察数", "合计价格观察", "最新成交日期", "来源工作簿"])
    conn = store.connect(user_id)
    try:
        for r in conn.execute(
            "SELECT unit, SUM(CASE WHEN basis='quote' THEN 1 ELSE 0 END) q, SUM(CASE WHEN basis='deal' THEN 1 ELSE 0 END) d, "
            "COUNT(*) tot, MAX(CASE WHEN basis='deal' THEN source_date END) max_d, MIN(source_file) sf "
            "FROM products GROUP BY unit ORDER BY unit"
        ):
            ws1.append([r["unit"], r["q"], r["d"], r["tot"], r["max_d"] or "", r["sf"]])
        ws2 = wb.create_sheet("产品价格总表")
        ws2.append(["unit", "model_number", "norm_model", "name", "specification", "price", "basis", "采用主价(报价优先)", "category", "brand", "description", "source_file", "source_sheet", "source_row", "source_date"])
        seen_main: set[tuple[str, str, str]] = set()
        for r in conn.execute("SELECT * FROM products ORDER BY unit, CASE WHEN basis='quote' THEN 0 ELSE 1 END, source_date DESC, source_row ASC"):
            mkey = (r["unit"], r["norm_model"] or ("NAME:" + r["name"]), r["name"] if not r["norm_model"] else "")
            is_main = mkey not in seen_main
            if is_main:
                seen_main.add(mkey)
            ws2.append([
                r["unit"], r["model_number"], r["norm_model"], r["name"], r["specification"], r["price"],
                "报价" if r["basis"] == "quote" else "成交", "是" if is_main else "否", r["category"], r["brand"],
                r["description"], r["source_file"], r["source_sheet"], r["source_row"], r["source_date"],
            ])
        ws3 = wb.create_sheet("差异与待确认")
        ws3.append(["类型", "客户", "型号/名称", "说明", "来源"])
        for r in conn.execute(
            "SELECT p.unit, p.model_number, p.name, p.price AS qp, "
            "(SELECT d.price FROM products d WHERE d.unit=p.unit AND d.norm_model=p.norm_model AND d.basis='deal' ORDER BY d.source_date DESC, d.source_row DESC LIMIT 1) AS dp "
            "FROM products p WHERE p.basis='quote' AND p.model_number<>''"
        ):
            if r["dp"] is not None and abs(float(r["qp"]) - float(r["dp"])) > 1e-6:
                ws3.append(["报价与最近成交不一致", r["unit"], f"{r['model_number']} {r['name']}", f"报价 {r['qp']:g} 元 vs 最近成交 {r['dp']:g} 元（按规则报价优先，调价需确认）", "products 表"])
        for r in conn.execute("SELECT DISTINCT unit, sheet, source_row, biz_date, anomaly FROM shipment_items WHERE anomaly<>'' AND anomaly NOT LIKE '%无型号%' ORDER BY unit, source_row LIMIT 300"):
            ws3.append(["日期/型号异常标记", r["unit"], r["sheet"], f"第{r['source_row']}行 日期{r['biz_date']}：{r['anomaly']}（保留原值未强改）", "shipment_items 表"])
        nm = conn.execute("SELECT COUNT(*) FROM products WHERE model_number=''").fetchone()[0]
        ws3.append(["无型号行提示", "多客户", "model_number 为空", f"共 {nm} 条无型号价格观察，按客户+名称+规格区分，未合并覆盖", "products 表"])
    finally:
        conn.close()
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out))
    wb.close()
    # read-back check
    wb2 = Workbook()  # placeholder replaced below
    from openpyxl import load_workbook

    rb = load_workbook(str(out), read_only=True, data_only=True)
    assert len(rb.sheetnames) == 3 and rb["产品价格总表"].max_row > 1
    rows_n = rb["产品价格总表"].max_row - 1
    rb.close()
    store.set_kv(user_id, "price_summary_export", {"path": str(out), "rows": rows_n})
    return str(out)


