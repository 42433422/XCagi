from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func

from app.utils.operational_errors import RECOVERABLE_ERRORS

from .plugins import AnalysisPlugin, PluginResult


def _month_start(date):
    return date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _shipment_totals(db, start, end, *, revenue_only=False):
    from app.db.models.shipment import ShipmentRecord as shipment

    revenue = func.coalesce(func.sum(shipment.amount), 0)
    query = (
        db.query(revenue)
        if revenue_only
        else db.query(revenue.label("revenue"), func.count(shipment.id).label("count"))
    )
    query = query.filter(shipment.created_at >= start, shipment.created_at < end)
    return query.scalar() if revenue_only else query.first()


def _trend_rows(months, now, *, revenue_only=False):
    # Historical charts keep their leading zero-width bucket and 30-day offsets.
    # The dashboard has its own calendar-aligned reporting bounds.
    from app.db.session import get_db

    with get_db() as db:
        for i in range(months):
            start = _month_start(now() - timedelta(days=30 * i))
            end = start if i == months - 1 else (start + timedelta(days=32)).replace(day=1)
            yield (
                start.strftime("%Y-%m"),
                _shipment_totals(db, start, end, revenue_only=revenue_only),
            )


def _ranking(db, start, dimension, limit, *columns, end=None, amount_label="total"):
    from app.db.models.shipment import ShipmentRecord as shipment

    amount = func.sum(shipment.amount)
    query = db.query(dimension, func.coalesce(amount, 0).label(amount_label), *columns)
    query = query.filter(shipment.created_at >= start)
    if end is not None:
        query = query.filter(shipment.created_at < end)
    return query.group_by(dimension).order_by(amount.desc()).limit(limit).all()


def _stock_value(model, price):
    from sqlalchemy import Float, cast

    return func.coalesce(func.sum(cast(model.quantity, Float) * cast(price, Float)), 0.0)


def _active_value(db, model, price):
    return db.query(_stock_value(model, price)).filter(model.is_active == 1).scalar()


def _stock_totals(db, model, price) -> dict[str, Any]:
    count = db.query(func.count(model.id)).filter(model.is_active == 1).scalar()
    value = _active_value(db, model, price)
    return {"total_items": int(count or 0), "total_value": round(float(value or 0), 2)}


def _material_categories(db, *columns):
    from app.db.models.material import Material

    return (
        db.query(
            Material.category, _stock_value(Material, Material.unit_price).label("value"), *columns
        )
        .filter(Material.is_active == 1)
        .group_by(Material.category)
        .all()
    )


@dataclass
class FinancialMetrics:
    total_revenue: float = 0.0
    total_cost: float = 0.0
    gross_profit: float = 0.0
    profit_margin: float = 0.0
    order_count: int = 0
    avg_order_value: float = 0.0


class FinancialReportPlugin(AnalysisPlugin):
    key = "financial_report"
    title = "财务报表分析"

    def run(self, payload: dict[str, Any]) -> PluginResult:
        try:
            metrics = self._calculate_financial_metrics(payload)
            monthly_data = self._get_monthly_breakdown()
            product_analysis = self._get_product_profitability()
            customer_analysis = self._get_customer_analysis()

            summary = (
                f"本期营收 ¥{metrics.total_revenue:,.2f}，"
                f"成本估算 ¥{metrics.total_cost:,.2f}，"
                f"毛利润 ¥{metrics.gross_profit:,.2f}（毛利率 {metrics.profit_margin:.1f}%），"
                f"共 {metrics.order_count} 笔订单。"
            )

            return PluginResult(
                key=self.key,
                title=self.title,
                level="info",
                summary=summary,
                details={
                    "metrics": {
                        "total_revenue": round(metrics.total_revenue, 2),
                        "total_cost": round(metrics.total_cost, 2),
                        "gross_profit": round(metrics.gross_profit, 2),
                        "profit_margin": round(metrics.profit_margin, 2),
                        "order_count": metrics.order_count,
                        "avg_order_value": round(metrics.avg_order_value, 2),
                    },
                    "monthly_breakdown": monthly_data,
                    "product_analysis": product_analysis[:10],
                    "customer_analysis": customer_analysis[:10],
                },
            )
        except RECOVERABLE_ERRORS as e:
            return PluginResult(
                key=self.key,
                title=self.title,
                level="warn",
                summary=f"财务分析执行失败：{str(e)}",
                details={"message": str(e)},
            )

    def _calculate_financial_metrics(self, payload: dict[str, Any]) -> FinancialMetrics:
        from app.db.models.shipment import ShipmentRecord
        from app.db.session import get_db

        metrics = FinancialMetrics()

        with get_db() as db:
            month_start = _month_start(datetime.now())

            result = (
                db.query(
                    func.coalesce(func.sum(ShipmentRecord.amount), 0).label("total_revenue"),
                    func.count(ShipmentRecord.id).label("order_count"),
                    func.coalesce(func.avg(ShipmentRecord.amount), 0).label("avg_order"),
                )
                .filter(
                    ShipmentRecord.created_at >= month_start,
                    ShipmentRecord.status == "completed",
                )
                .first()
            )

            if result:
                metrics.total_revenue = float(result.total_revenue or 0)
                metrics.order_count = int(result.order_count or 0)
                metrics.avg_order_value = float(result.avg_order or 0)

            cost_result = self._estimate_cost(db)
            metrics.total_cost = cost_result

            metrics.gross_profit = metrics.total_revenue - metrics.total_cost

            if metrics.total_revenue > 0:
                metrics.profit_margin = (metrics.gross_profit / metrics.total_revenue) * 100

        return metrics

    def _estimate_cost(self, db) -> float:
        try:
            from app.db.models.material import Material

            inv_val = _active_value(db, Material, Material.unit_price)
            return float(inv_val or 0) * 0.3
        except RECOVERABLE_ERRORS:
            return 0.0

    def _get_monthly_breakdown(self) -> list[dict[str, Any]]:
        try:
            monthly_data = [
                {
                    "month": month,
                    "revenue": round(float(result.revenue or 0), 2),
                    "order_count": int(result.count or 0),
                }
                for month, result in _trend_rows(6, datetime.now)
            ]
            return list(reversed(monthly_data))
        except RECOVERABLE_ERRORS:
            return []

    def _get_product_profitability(self) -> list[dict[str, Any]]:
        try:
            from app.db.models.shipment import ShipmentRecord
            from app.db.session import get_db

            with get_db() as db:
                results = _ranking(
                    db,
                    _month_start(datetime.now()),
                    ShipmentRecord.product_name,
                    15,
                    func.coalesce(func.sum(ShipmentRecord.quantity_kg), 0).label("total_qty"),
                    func.count(ShipmentRecord.id).label("order_count"),
                    func.coalesce(func.avg(ShipmentRecord.unit_price), 0).label("avg_price"),
                    amount_label="total_revenue",
                )
                return [
                    {
                        "product_name": r.product_name,
                        "total_revenue": round(float(r.total_revenue or 0), 2),
                        "total_qty": round(float(r.total_qty or 0), 2),
                        "order_count": int(r.order_count or 0),
                        "avg_price": round(float(r.avg_price or 0), 2),
                    }
                    for r in results
                ]
        except RECOVERABLE_ERRORS:
            return []

    def _get_customer_analysis(self) -> list[dict[str, Any]]:
        try:
            from app.db.models.shipment import ShipmentRecord
            from app.db.session import get_db

            with get_db() as db:
                results = _ranking(
                    db,
                    _month_start(datetime.now()),
                    ShipmentRecord.purchase_unit,
                    10,
                    func.count(ShipmentRecord.id).label("order_count"),
                    func.coalesce(func.avg(ShipmentRecord.amount), 0).label("avg_order"),
                    amount_label="total_amount",
                )
                return [
                    {
                        "customer": r.purchase_unit,
                        "total_amount": round(float(r.total_amount or 0), 2),
                        "order_count": int(r.order_count or 0),
                        "avg_order_value": round(float(r.avg_order or 0), 2),
                    }
                    for r in results
                ]
        except RECOVERABLE_ERRORS:
            return []


class InventoryValuationPlugin(AnalysisPlugin):
    key = "inventory_valuation"
    title = "库存价值评估"

    def run(self, payload: dict[str, Any]) -> PluginResult:
        try:
            material_valuation = self._get_material_valuation()
            product_valuation = self._get_product_valuation()
            low_stock_items = self._get_low_stock_items()

            total_value = material_valuation["total_value"] + product_valuation["total_value"]

            summary = (
                f"库存总估值 ¥{total_value:,.2f} "
                f"(原材料 ¥{material_valuation['total_value']:,.2f} + 成品 ¥{product_valuation['total_value']:,.2f})，"
                f"{low_stock_items['count']} 项低于安全库存。"
            )

            return PluginResult(
                key=self.key,
                title=self.title,
                level="warn" if low_stock_items["count"] > 0 else "info",
                summary=summary,
                details={
                    "materials": material_valuation,
                    "products": product_valuation,
                    "low_stock_alerts": low_stock_items["items"][:10],
                    "total_inventory_value": round(total_value, 2),
                },
            )
        except RECOVERABLE_ERRORS as e:
            return PluginResult(
                key=self.key,
                title=self.title,
                level="warn",
                summary=f"库存评估失败：{str(e)}",
                details={"message": str(e)},
            )

    def _get_material_valuation(self) -> dict[str, Any]:
        try:
            from app.db.models.material import Material
            from app.db.session import get_db

            with get_db() as db:
                totals = _stock_totals(db, Material, Material.unit_price)
                categories = _material_categories(db, func.count(Material.id).label("count"))
                totals["categories"] = [
                    {
                        "category": c[0] or "未分类",
                        "value": round(float(c[1] or 0), 2),
                        "count": int(c[2] or 0),
                    }
                    for c in categories
                ]
                return totals
        except RECOVERABLE_ERRORS:
            return {"total_items": 0, "total_value": 0.0, "categories": []}

    def _get_product_valuation(self) -> dict[str, Any]:
        try:
            from app.db.models.product import Product
            from app.db.session import get_db

            with get_db() as db:
                return _stock_totals(db, Product, Product.price)
        except RECOVERABLE_ERRORS:
            return {"total_items": 0, "total_value": 0.0}

    def _get_low_stock_items(self) -> dict[str, Any]:
        try:
            from app.db.models.material import Material
            from app.db.session import get_db

            with get_db() as db:
                items = (
                    db.query(
                        Material.name,
                        Material.category,
                        Material.quantity,
                        Material.min_stock,
                        Material.unit_price,
                    )
                    .filter(
                        Material.is_active == 1,
                        Material.min_stock > 0,
                        Material.quantity < Material.min_stock,
                    )
                    .limit(20)
                    .all()
                )

                return {
                    "count": len(items),
                    "items": [
                        {
                            "name": m.name,
                            "category": m.category,
                            "current": float(m.quantity or 0),
                            "min_required": float(m.min_stock or 0),
                            "unit_price": float(m.unit_price or 0),
                        }
                        for m in items
                    ],
                }
        except RECOVERABLE_ERRORS:
            return {"count": 0, "items": []}
