from __future__ import annotations

from datetime import datetime
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .financial_plugins import FinancialReportPlugin, InventoryValuationPlugin
from .plugins import (
    AnalysisPlugin,
    ForecastHeuristicPlugin,
    IndustryStrategyPlugin,
    PluginResult,
    RuleStatsPlugin,
    TimeSeriesModelPlugin,
)


class KittenReportExportService:
    """
    小猫分析报告导出（混合模式）：
    - 前端提供会话与数据摘要
    - 后端执行插件算法（规则/预测/行业策略/财务报表/库存评估）
    - 后端生成并返回可下载 XLSX
    """

    def __init__(self) -> None:
        self.plugins: list[AnalysisPlugin] = [
            RuleStatsPlugin(),
            TimeSeriesModelPlugin(),
            ForecastHeuristicPlugin(),
            IndustryStrategyPlugin(),
            FinancialReportPlugin(),
            InventoryValuationPlugin(),
        ]

    def collect_plugin_results(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        dataset = payload.get("dataset") or {}
        messages = payload.get("messages") or []
        result = payload.get("result") or {}
        phase = str(payload.get("phase") or "unknown")
        industry = str(payload.get("industry") or "通用")
        plugin_payload = {
            "dataset": dataset,
            "messages": messages,
            "result": result,
            "phase": phase,
            "industry": industry,
        }
        return [self._plugin_to_dict(plugin.run(plugin_payload)) for plugin in self.plugins]

    def build_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        dataset = payload.get("dataset") or {}
        messages = payload.get("messages") or []
        result = payload.get("result") or {}
        phase = str(payload.get("phase") or "unknown")
        industry = str(payload.get("industry") or "通用")

        plugin_results = self.collect_plugin_results(payload)
        xlsx_bytes = self._build_workbook(
            dataset=dataset,
            messages=messages,
            result=result,
            phase=phase,
            industry=industry,
            plugin_results=plugin_results,
        )
        file_name = f"小猫分析报告_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        return {"file_name": file_name, "content": xlsx_bytes, "plugins": plugin_results}

    @staticmethod
    def _plugin_to_dict(item: PluginResult) -> dict[str, Any]:
        return {
            "key": item.key,
            "title": item.title,
            "level": item.level,
            "summary": item.summary,
            "details": item.details,
        }

    def _build_workbook(
        self,
        *,
        dataset: dict[str, Any],
        messages: list[dict[str, Any]],
        result: dict[str, Any],
        phase: str,
        industry: str,
        plugin_results: list[dict[str, Any]],
    ) -> bytes:
        wb = Workbook()
        ws_summary = wb.active
        assert ws_summary is not None
        ws_summary.title = "报告摘要"
        ws_summary.append(["字段", "内容"])
        ws_summary.append(["报告标题", str(result.get("title") or "AI 分析")])
        ws_summary.append(["报告时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
        ws_summary.append(["分析阶段", phase])
        ws_summary.append(["行业", industry])
        ws_summary.append(["摘要", str(result.get("summary") or "")])

        if dataset:
            ws_summary.append(["数据文件", str(dataset.get("name") or "")])
            ws_summary.append(
                [
                    "数据规模",
                    f"{int(dataset.get('rows') or 0)} 行 / {int(dataset.get('columns') or 0)} 列",
                ]
            )

        ws_alg = wb.create_sheet("算法洞察")
        ws_alg.append(["插件", "级别", "结论", "详情"])
        for item in plugin_results:
            ws_alg.append(
                [
                    item.get("title", ""),
                    item.get("level", ""),
                    item.get("summary", ""),
                    str(item.get("details", {})),
                ]
            )

        ws_chat = wb.create_sheet("对话记录")
        ws_chat.append(["序号", "角色", "时间", "内容"])
        if messages:
            for idx, msg in enumerate(messages, start=1):
                ws_chat.append(
                    [
                        idx,
                        "AI" if str(msg.get("role", "")) == "ai" else "用户",
                        str(msg.get("time") or ""),
                        self._html_to_text(str(msg.get("content") or "")),
                    ]
                )
        else:
            ws_chat.append([1, "系统", "", "暂无对话记录"])

        if dataset:
            ws_dataset = wb.create_sheet("数据摘要")
            ws_dataset.append(["字段", "内容"])
            ws_dataset.append(["文件名", str(dataset.get("name") or "")])
            ws_dataset.append(["总行数", int(dataset.get("rows") or 0)])
            ws_dataset.append(["总列数", int(dataset.get("columns") or 0)])
            ws_dataset.append(["字段列表", "、".join(dataset.get("fieldNames") or [])])
            ws_dataset.append(["预览文本", str(dataset.get("previewText") or "")])

        self._add_financial_sheet(wb, plugin_results)

        output = BytesIO()
        wb.save(output)
        output.seek(0)
        return output.read()

    def _add_financial_sheet(self, wb: Workbook, plugin_results: list[dict[str, Any]]) -> None:
        financial_plugin = next(
            (p for p in plugin_results if p.get("key") == "financial_report"), None
        )
        inventory_plugin = next(
            (p for p in plugin_results if p.get("key") == "inventory_valuation"), None
        )

        if not financial_plugin and not inventory_plugin:
            return

        header_font = Font(bold=True, size=11, color="FFFFFF")
        header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center")
        thin_border = Border(
            left=Side(style="thin"),
            right=Side(style="thin"),
            top=Side(style="thin"),
            bottom=Side(style="thin"),
        )

        ws_fin = wb.create_sheet("财务报表")
        current_row = 1
        ws_fin.cell(row=current_row, column=1, value="📊 小猫财务分析报告").font = Font(
            bold=True, size=16
        )
        ws_fin.merge_cells(f"A{current_row}:D{current_row}")
        current_row += 2

        def write_row(*values):
            nonlocal current_row
            cells = []
            for col, value in enumerate(values, 1):
                cell = ws_fin.cell(row=current_row, column=col, value=value)
                cell.border = thin_border
                cells.append(cell)
            current_row += 1
            return cells

        def section(title, *headers, alert=False, gap=2):
            nonlocal current_row
            current_row += gap
            ws_fin.cell(row=current_row, column=1, value=title).font = (
                Font(bold=True, color="FF0000") if alert else Font(bold=True, size=12)
            )
            current_row += 1
            fill = (
                PatternFill(start_color="FFC000", end_color="FFC000", fill_type="solid")
                if alert
                else header_fill
            )
            for cell in write_row(*headers):
                cell.font = header_font
                cell.fill = fill
                cell.alignment = header_alignment

        if financial_plugin:
            details = financial_plugin.get("details", {})
            metrics = details.get("metrics", {})
            section("核心财务指标", "指标", "数值", "单位", gap=0)
            for label, key, unit in (
                ("总营收", "total_revenue", "¥"),
                ("成本估算", "total_cost", "¥"),
                ("毛利润", "gross_profit", "¥"),
                ("毛利率", "profit_margin", "%"),
                ("订单数量", "order_count", "笔"),
                ("平均订单额", "avg_order_value", "¥"),
            ):
                value = metrics.get(key, 0)
                if isinstance(value, (int, float)):
                    value = round(value, 2)
                write_row(label, value, unit)[1].alignment = Alignment(horizontal="right")

            monthly_data = details.get("monthly_breakdown", [])
            if monthly_data:
                section("月度营收趋势", "月份", "营收 (¥)", "订单数")
                for month in monthly_data:
                    write_row(
                        month.get("month"),
                        round(month.get("revenue", 0), 2),
                        month.get("order_count", 0),
                    )

            product_analysis = details.get("product_analysis", [])
            if product_analysis:
                section("产品销售排行 (Top 10)", "产品名称", "总营收 (¥)", "销量", "订单数")
                for product in product_analysis[:10]:
                    write_row(
                        product.get("product_name"),
                        round(product.get("total_revenue", 0), 2),
                        round(product.get("total_qty", 0), 2),
                        product.get("order_count", 0),
                    )

            customer_analysis = details.get("customer_analysis", [])
            if customer_analysis:
                section("客户销售排行 (Top 10)", "客户名称", "总金额 (¥)", "订单数", "平均订单额")
                for customer in customer_analysis[:10]:
                    write_row(
                        customer.get("customer"),
                        round(customer.get("total_amount", 0), 2),
                        customer.get("order_count", 0),
                        round(customer.get("avg_order_value", 0), 2),
                    )

        if inventory_plugin:
            details = inventory_plugin.get("details", {})
            section("📦 库存价值评估", "类别", "项目数", "估值 (¥)")
            materials = details.get("materials", {})
            products = details.get("products", {})
            for label, stock in (("原材料", materials), ("成品/产品", products)):
                write_row(label, stock.get("total_items", 0), round(stock.get("total_value", 0), 2))
            total_inv = materials.get("total_value", 0) + products.get("total_value", 0)
            total = write_row("合计", None, round(total_inv, 2))
            total[0].font = total[2].font = Font(bold=True)

            low_stock = details.get("low_stock_alerts", [])
            if low_stock:
                section(
                    "⚠️ 低库存预警",
                    "物料名称",
                    "当前库存",
                    "安全库存",
                    "单价 (¥)",
                    alert=True,
                    gap=1,
                )
                for item in low_stock[:10]:
                    write_row(
                        item.get("name"),
                        item.get("current"),
                        item.get("min_required"),
                        item.get("unit_price"),
                    )

        for col in range(1, 5):
            ws_fin.column_dimensions[get_column_letter(col)].width = 22

    @staticmethod
    def _html_to_text(content: str) -> str:
        text = content.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
        text = text.replace("<strong>", "").replace("</strong>", "")
        text = text.replace("&nbsp;", " ").replace("&amp;", "&")
        return text
