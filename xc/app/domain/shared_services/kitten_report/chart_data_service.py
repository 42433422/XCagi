from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin
from app.utils.operational_errors import RECOVERABLE_ERRORS

from .financial_plugins import (
    _material_categories,
    _month_start,
    _ranking,
    _shipment_totals,
    _trend_rows,
)

logger = logging.getLogger(__name__)

# 出货表没有采购成本字段，利润按行业演示口径估算；页面必须明示这是估算值。
COST_ESTIMATE_RATIO = 0.30


def _month_starts(months: int) -> list[datetime]:
    """返回最近 N 个月的月初（含当月），按时间升序。"""
    now = datetime.now()
    starts: list[datetime] = []
    for offset in range(months - 1, -1, -1):
        year, month = now.year, now.month - offset
        while month <= 0:
            month += 12
            year -= 1
        starts.append(datetime(year, month, 1))
    return starts


def _next_month(start: datetime) -> datetime:
    if start.month == 12:
        return datetime(start.year + 1, 1, 1)
    return datetime(start.year, start.month + 1, 1)


def _chart(kind: str, title: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"success": True, "type": kind, "data": data, "title": title}


class ChartDataService(NeuroEventPublisherMixin):
    def __init__(self):
        pass

    def get_financial_dashboard(self, months: int = 6) -> dict[str, Any]:
        """经营/财报可视化看板：KPI、图表序列与明细表一次取数。"""
        months = max(1, min(int(months or 6), 24))
        try:
            from sqlalchemy import and_, case
            from sqlalchemy import func as sa_func

            from app.db.models.shipment import ShipmentRecord
            from app.db.session import get_db

            starts = _month_starts(months)
            labels = [start.strftime("%Y-%m") for start in starts]
            revenue: list[float] = []
            orders: list[int] = []
            current_start = starts[-1]

            with get_db() as db:
                for idx, start in enumerate(starts):
                    end = starts[idx + 1] if idx + 1 < len(starts) else _next_month(start)
                    row = _shipment_totals(db, start, end)
                    revenue.append(round(float((row or (0, 0))[0] or 0), 2))
                    orders.append(int((row or (0, 0))[1] or 0))

                end = _next_month(current_start)
                orders_count = sa_func.count(ShipmentRecord.id).label("orders")
                product_rows = _ranking(
                    db,
                    current_start,
                    ShipmentRecord.product_name,
                    20,
                    sa_func.coalesce(sa_func.sum(ShipmentRecord.quantity_kg), 0).label("kg"),
                    sa_func.coalesce(sa_func.sum(ShipmentRecord.quantity_tins), 0).label("tins"),
                    orders_count,
                    end=end,
                    amount_label="revenue",
                )
                customer_rows = _ranking(
                    db,
                    current_start,
                    ShipmentRecord.purchase_unit,
                    20,
                    orders_count,
                    end=end,
                )

            cost = [round(value * COST_ESTIMATE_RATIO, 2) for value in revenue]
            profit = [round(value - item, 2) for value, item in zip(revenue, cost)]

            month_total = revenue[-1]
            product_table = [
                {
                    "rank": idx + 1,
                    "product_name": row.product_name,
                    "revenue": round(float(row.revenue or 0), 2),
                    "quantity_kg": round(float(row.kg or 0), 2),
                    "quantity_tins": int(row.tins or 0),
                    "orders": int(row.orders or 0),
                    "share_pct": round(float(row.revenue or 0) / month_total * 100, 1)
                    if month_total
                    else 0,
                }
                for idx, row in enumerate(product_rows)
            ]
            customer_table = [
                {
                    "rank": idx + 1,
                    "customer": row.purchase_unit,
                    "revenue": round(float(row.total or 0), 2),
                    "orders": int(row.orders or 0),
                    "avg_order": round(float(row.total or 0) / int(row.orders or 1), 2),
                    "share_pct": round(float(row.total or 0) / month_total * 100, 1)
                    if month_total
                    else 0,
                }
                for idx, row in enumerate(customer_rows)
            ]

            inventory_table: list[dict[str, Any]] = []
            try:
                from app.db.models.material import Material

                with get_db() as db:
                    low = and_(Material.min_stock > 0, Material.quantity < Material.min_stock)
                    rows = _material_categories(
                        db,
                        sa_func.count(Material.id).label("items"),
                        sa_func.coalesce(sa_func.sum(case((low, 1), else_=0)), 0).label(
                            "low_stock"
                        ),
                    )
                inventory_table = [
                    {
                        "category": row.category or "未分类",
                        "value": round(float(row.value or 0), 2),
                        "items": int(row.items or 0),
                        "low_stock": int(row.low_stock or 0),
                    }
                    for row in rows
                ]
            except RECOVERABLE_ERRORS:
                logger.exception("financial dashboard inventory failed")

            monthly_table = [
                {
                    "month": labels[idx],
                    "revenue": revenue[idx],
                    "orders": orders[idx],
                    "estimated_cost": cost[idx],
                    "profit": profit[idx],
                    "margin_pct": round(profit[idx] / revenue[idx] * 100, 1) if revenue[idx] else 0,
                }
                for idx in range(months)
            ]

            total_revenue = round(sum(revenue), 2)
            total_orders = sum(orders)
            inventory_value = round(sum(item["value"] for item in inventory_table), 2)
            low_stock_total = sum(item["low_stock"] for item in inventory_table)
            current_revenue = revenue[-1]
            previous_revenue = revenue[-2] if len(revenue) > 1 else 0
            delta_pct = (
                round((current_revenue - previous_revenue) / previous_revenue * 100, 1)
                if previous_revenue
                else None
            )

            return {
                "success": True,
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "months": months,
                "cost_estimate_ratio": COST_ESTIMATE_RATIO,
                "kpis": [
                    {
                        "key": "month_revenue",
                        "label": "本月营收",
                        "value": current_revenue,
                        "unit": "元",
                        "delta_pct": delta_pct,
                    },
                    {
                        "key": "period_revenue",
                        "label": f"近{months}月营收",
                        "value": total_revenue,
                        "unit": "元",
                    },
                    {
                        "key": "orders",
                        "label": f"近{months}月出货单",
                        "value": total_orders,
                        "unit": "单",
                    },
                    {
                        "key": "gross_profit",
                        "label": "估算毛利",
                        "value": round(total_revenue * (1 - COST_ESTIMATE_RATIO), 2),
                        "unit": "元",
                    },
                    {
                        "key": "inventory_value",
                        "label": "原料库存货值",
                        "value": inventory_value,
                        "unit": "元",
                        "hint": f"{low_stock_total} 项低于安全库存" if low_stock_total else "",
                    },
                ],
                "charts": {
                    "revenue_trend": {
                        "labels": labels,
                        "revenue": revenue,
                        "orders": orders,
                        "cost": cost,
                        "profit": profit,
                    },
                    "product_mix": {
                        "labels": [item["product_name"] for item in product_table],
                        "values": [item["revenue"] for item in product_table],
                    },
                    "customer_ranking": {
                        "labels": [item["customer"] for item in customer_table],
                        "amounts": [item["revenue"] for item in customer_table],
                        "orders": [item["orders"] for item in customer_table],
                    },
                    "inventory_mix": {
                        "labels": [item["category"] for item in inventory_table],
                        "values": [item["value"] for item in inventory_table],
                    },
                },
                "tables": {
                    "monthly": monthly_table,
                    "products": product_table,
                    "customers": customer_table,
                    "inventory": inventory_table,
                },
                "notes": [
                    "数据来源：系统业务库的出货记录、原材料与产品库存，按当前账号可见数据实时聚合。",
                    f"利润为演示口径：按营收的 {int(COST_ESTIMATE_RATIO * 100)}% 估算成本，正式财报请以财务账套为准。",
                    "产品与客户明细取本月数据；趋势与 KPI 覆盖所选月份区间。",
                ],
            }
        except RECOVERABLE_ERRORS:
            logger.exception("get_financial_dashboard failed")
            return {"success": False, "message": "经营看板数据暂不可用，请稍后重试"}

    def get_revenue_chart_data(self, months: int = 6) -> dict[str, Any]:
        try:
            chart_data: dict[str, list[Any]] = {"labels": [], "revenue": [], "orders": []}
            for month, result in _trend_rows(months, datetime.now):
                chart_data["labels"].insert(0, month)
                chart_data["revenue"].insert(0, round(float(result[0] or 0), 2))
                chart_data["orders"].insert(0, int(result[1] or 0))

            return _chart("line", "月度营收趋势", chart_data)
        except RECOVERABLE_ERRORS:
            logger.exception("get_revenue_chart_data failed")
            return {"success": False, "message": "营收图表暂不可用"}

    def get_product_pie_chart_data(self) -> dict[str, Any]:
        try:
            from app.db.models.shipment import ShipmentRecord
            from app.db.session import get_db

            month_start = _month_start(datetime.now())
            with get_db() as db:
                results = _ranking(db, month_start, ShipmentRecord.product_name, 10)
                labels = [r.product_name for r in results]
                values = [round(float(r.total or 0), 2) for r in results]

            return _chart("pie", "产品销售占比（本月）", {"labels": labels, "values": values})
        except RECOVERABLE_ERRORS:
            logger.exception("get_product_pie_chart_data failed")
            return {"success": False, "message": "产品图表暂不可用"}

    def get_customer_bar_chart_data(self) -> dict[str, Any]:
        try:
            from sqlalchemy import func as sa_func

            from app.db.models.shipment import ShipmentRecord
            from app.db.session import get_db

            month_start = _month_start(datetime.now())
            with get_db() as db:
                results = _ranking(
                    db,
                    month_start,
                    ShipmentRecord.purchase_unit,
                    8,
                    sa_func.count(ShipmentRecord.id).label("count"),
                )
                data = {
                    "labels": [
                        (
                            r.purchase_unit[:10] + "..."
                            if len(r.purchase_unit) > 10
                            else r.purchase_unit
                        )
                        for r in results
                    ],
                    "amounts": [round(float(r.total or 0), 2) for r in results],
                    "orders": [int(r.count or 0) for r in results],
                }

            return _chart("bar", "客户销售额排行（本月）", data)
        except RECOVERABLE_ERRORS:
            logger.exception("get_customer_bar_chart_data failed")
            return {"success": False, "message": "客户图表暂不可用"}

    def get_profit_trend_chart_data(self, months: int = 6) -> dict[str, Any]:
        try:
            chart_data: dict[str, list[Any]] = {
                "labels": [],
                "revenue": [],
                "estimated_cost": [],
                "profit": [],
            }
            for month, result in _trend_rows(months, datetime.now, revenue_only=True):
                revenue = float(result or 0)
                estimated_cost = revenue * COST_ESTIMATE_RATIO
                chart_data["labels"].insert(0, month)
                chart_data["revenue"].insert(0, round(revenue, 2))
                chart_data["estimated_cost"].insert(0, round(estimated_cost, 2))
                chart_data["profit"].insert(0, round(revenue - estimated_cost, 2))

            return _chart("mixed", "营收成本利润趋势", chart_data)
        except RECOVERABLE_ERRORS:
            logger.exception("get_profit_trend_chart_data failed")
            return {"success": False, "message": "利润图表暂不可用"}

    def get_inventory_chart_data(self) -> dict[str, Any]:
        try:
            from app.db.session import get_db

            with get_db() as db:
                category_results = _material_categories(db)
                categories = []
                values = []

                for cat, val in category_results:
                    if val and val > 0:
                        categories.append(cat or "未分类")
                        values.append(round(float(val), 2))

            return _chart(
                "doughnut", "原材料库存价值分布", {"labels": categories, "values": values}
            )
        except RECOVERABLE_ERRORS as e:
            from sqlalchemy.exc import ProgrammingError

            if (
                isinstance(e, ProgrammingError)
                and getattr(getattr(e, "orig", None), "pgcode", None) == "42P01"
            ):
                return _chart("doughnut", "原材料库存价值分布", {"labels": [], "values": []})
            logger.exception("get_inventory_chart_data failed")
            return {"success": False, "message": "库存图表暂不可用"}

    def get_all_charts_data(self) -> dict[str, Any]:
        return {
            "revenue_trend": self.get_revenue_chart_data(),
            "product_distribution": self.get_product_pie_chart_data(),
            "customer_ranking": self.get_customer_bar_chart_data(),
            "profit_analysis": self.get_profit_trend_chart_data(),
            "inventory_breakdown": self.get_inventory_chart_data(),
        }


chart_service = ChartDataService()


# NEURO-DDD: 为 Services 层类添加 instrumentation
from app.neuro_bus.neuro_service_instrumentation import instrument_service_layer_class

instrument_service_layer_class(
    ChartDataService, "app.domain.shared_services.kitten_report.chart_data_service"
)
