"""统计销售、库存和采购。"""

from calendar import monthrange
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, cast

import pandas as pd  # noqa: F401 - compatibility patch point for existing tests/extensions
from sqlalchemy import func
from sqlalchemy.orm import joinedload, lazyload

from app.db.models import (
    Customer,
    InventoryLedger,
    InventoryTransaction,
    Product,
    PurchaseOrder,
    SalesOrder,
    SalesOrderItem,
    ShipmentRecord,
    Supplier,
    Warehouse,
)
from app.db.models.sales import inclusive_order_bound, sales_status_predicate
from app.db.session import get_db
from app.domain.shared_services.report_export import export_report_to_excel
from app.domain.value_objects.date_range import reporting_date_bounds
from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin
from app.utils.time import as_date

REPORT_FILTERS = {
    "sales": (
        "start_date",
        "end_date",
        "period",
        "group_by",
        "customer_id",
        "customer_name",
        "order_no",
        "status",
        "payment_state",
        "min_amount_exclusive",
        "region",
    ),
    "inventory": ("warehouse_id", "category", "model_number"),
    "purchase": ("start_date", "end_date", "group_by"),
}


def report_source_ambiguous(params: dict[str, Any]) -> bool:
    """Explicit table rows cannot also claim a database query scope."""
    return params.get("data") is not None and any(
        params.get(key) not in (None, "") for keys in REPORT_FILTERS.values() for key in keys
    )


def resolve_report_type(params: dict[str, Any], user_message: str = "") -> str:
    kind = str(params.get("report_type") or "").removesuffix("_summary")
    if kind and kind != "report":
        return kind
    requested = [
        key
        for key, word in zip(REPORT_FILTERS, ("销售", "库存", "采购"), strict=True)
        if key in user_message.casefold() or word in user_message
    ]
    return requested[0] if len(requested) == 1 else "report"


def _day(value: date | None) -> str:
    return value.strftime("%Y-%m-%d") if value else "unknown"


def _sales_groups(
    pairs: list[Any], group_by: str, *, order_total: float | None = None
) -> dict[str, Any]:
    """Order lines use exact decimals and distinct orders. Historical shipments count rows."""
    shipments = order_total is None
    fields = {"product": "product_name", "customer": "customer_name", "date": "date"}
    if group_by not in fields:
        if shipments:
            return {"success": True, "data": [], "summary": {}}
        return {"success": False, "message": f"不支持的 group_by: {group_by}"}

    field = fields[group_by]
    by_product = group_by == "product"
    zero = 0 if shipments else Decimal("0")
    stats: dict[str, dict[str, Any]] = {}
    order_ids: dict[str, set[int]] = {}
    for item, parent in pairs:
        if by_product:
            key = item.product_name or f"产品{item.id}"
        elif group_by == "date":
            key = _day(item.created_at if shipments else parent.created_at)
        elif shipments:
            key = item.purchase_unit or f"客户{item.unit_id or item.id}"
        else:
            key = parent.customer_name or f"客户{parent.customer_id or parent.id}"

        if key not in stats:
            metric = "quantity" if by_product else "order_count"
            stats[key] = {field: key, metric: zero if by_product else 0, "amount": zero}
        row = stats[key]
        if by_product:
            row["quantity"] += float(item.quantity_kg or 0) if shipments else item.quantity or zero
        elif shipments:
            row["order_count"] += 1
        else:
            ids = order_ids.setdefault(key, set())
            ids.add(parent.id)
            row["order_count"] = len(ids)
        row["amount"] += float(item.amount or 0) if shipments else item.amount or zero

    data = list(stats.values())
    if not shipments:
        data.sort(key=lambda row: row[field])
        for row in data:
            row["amount"] = float(row["amount"])
    if by_product:
        quantity = sum(row["quantity"] for row in stats.values())
        if not shipments:
            quantity = float(quantity)
            for row in data:
                row["quantity"] = float(row["quantity"])
        summary = {"total_quantity": quantity}
    else:
        summary = {"total_customers" if group_by == "customer" else "total_days": len(data)}
    summary["total_amount"] = sum(row["amount"] for row in data) if shipments else order_total
    return {"success": True, "data": data, "summary": summary}


class ReportService(NeuroEventPublisherMixin):
    def query_report(self, kind: str, params: dict[str, Any]) -> dict[str, Any]:
        """Share the original report filters between execution and independent readback."""
        if kind not in REPORT_FILTERS:
            raise ValueError("unsupported report type")
        unsupported = {key for keys in REPORT_FILTERS.values() for key in keys} - set(
            REPORT_FILTERS[kind]
        )
        if any(params.get(key) not in (None, "") for key in unsupported):
            raise ValueError("unsupported report filters")
        return cast(
            dict[str, Any],
            getattr(self, f"get_{kind}_report")(
                **{key: params[key] for key in REPORT_FILTERS[kind] if params.get(key) is not None}
            ),
        )

    @staticmethod
    def _decimal_to_float(value: Any) -> Any:
        return float(value) if isinstance(value, Decimal) else value

    def get_sales_report(
        self,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        group_by: str = "product",
        customer_id: int | None = None,
        source: str = "sales_order",
        payment_state: str | None = None,
        min_amount_exclusive: Any = None,
        region: str | None = None,
        status: str | None = None,
        customer_name: str | None = None,
        order_no: str | None = None,
        period: str | None = None,
    ) -> dict[str, Any]:
        """按订单汇总销售，兼容指定来源的历史发货报表。"""
        start, end = reporting_date_bounds(period, start_date, end_date)
        since = inclusive_order_bound(start, end=False)
        until = inclusive_order_bound(end, end=True)
        if source == "shipment":
            return self._get_sales_report_from_shipments(since, until, group_by, customer_id)
        with get_db() as db:
            # The joined rows already contain the items used for aggregation.
            # Suppress the otherwise redundant select-in load for this query only.
            query = db.query(SalesOrderItem, SalesOrder).join(
                SalesOrder, SalesOrderItem.order_id == SalesOrder.id
            ).options(lazyload(SalesOrder.items))

            if since:
                query = query.filter(SalesOrder.created_at >= since)
            if until:
                query = query.filter(SalesOrder.created_at <= until)
            if customer_id is not None:
                query = query.filter(SalesOrder.customer_id == customer_id)
            if customer_name:
                query = query.filter(SalesOrder.customer_name == customer_name)
            if order_no:
                query = query.filter(SalesOrder.order_no == str(order_no))
            if status:
                query = query.filter(sales_status_predicate(status))
            if payment_state:
                query = query.filter(SalesOrder.payment_state == payment_state)
            if min_amount_exclusive is not None:
                query = query.filter(SalesOrder.total_amount > Decimal(str(min_amount_exclusive)))
            if region:
                query = query.join(Customer, SalesOrder.customer_id == Customer.id).filter(
                    Customer.contact_address.contains(str(region))
                )

            pairs = query.all()
            # Count each order once in the summary, even when it has multiple lines.
            totals = {order.id: order.total_amount or Decimal("0") for _, order in pairs}
            return _sales_groups(pairs, group_by, order_total=float(sum(totals.values())))

    def _get_sales_report_from_shipments(
        self,
        start_date: datetime | None,
        end_date: datetime | None,
        group_by: str,
        customer_id: int | None,
    ) -> dict[str, Any]:
        """读取历史发货记录的销售汇总。"""
        with get_db() as db:
            query = db.query(ShipmentRecord, func.count(ShipmentRecord.id).label("record_count"))

            if start_date:
                query = query.filter(ShipmentRecord.created_at >= start_date)
            if end_date:
                query = query.filter(ShipmentRecord.created_at <= end_date)
            if customer_id is not None:
                query = query.filter(ShipmentRecord.unit_id == customer_id)

            records = query.group_by(ShipmentRecord.id).all()

            return _sales_groups(records, group_by)

    def get_inventory_report(
        self,
        warehouse_id: int | None = None,
        category: str | None = None,
        model_number: str | None = None,
    ) -> dict[str, Any]:
        with get_db() as db:
            query = (
                db.query(InventoryLedger, Product)
                .join(Product)
                .options(joinedload(InventoryLedger.warehouse).load_only(Warehouse.name))
            )

            if warehouse_id is not None:
                query = query.filter(InventoryLedger.warehouse_id == warehouse_id)
            if category:
                query = query.filter(Product.category == category)
            if model_number:
                query = query.filter(Product.model_number == model_number)

            ledgers = query.all()

            product_inventory: dict[int, dict[str, Any]] = {}
            for ledger, product in ledgers:
                key = product.id
                if key not in product_inventory:
                    product_inventory[key] = {
                        "product_id": product.id,
                        "product_name": product.name,
                        "model_number": product.model_number,
                        "category": product.category,
                        "total_quantity": 0,
                        "available_quantity": 0,
                        "reserved_quantity": 0,
                        "warehouse_name": ledger.warehouse.name if ledger.warehouse else None,
                    }
                product_inventory[key]["total_quantity"] += float(ledger.quantity or 0)
                product_inventory[key]["available_quantity"] += float(
                    ledger.available_quantity or 0
                )
                product_inventory[key]["reserved_quantity"] += float(ledger.reserved_quantity or 0)

            return {
                "success": True,
                "data": list(product_inventory.values()),
                "summary": {
                    "total_products": len(product_inventory),
                    "total_quantity": sum(p["total_quantity"] for p in product_inventory.values()),
                    "total_available": sum(
                        p["available_quantity"] for p in product_inventory.values()
                    ),
                },
            }

    def get_purchase_report(
        self,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        group_by: str = "supplier",
    ) -> dict[str, Any]:
        with get_db() as db:
            query = db.query(PurchaseOrder)
            if group_by == "supplier":
                query = query.options(joinedload(PurchaseOrder.supplier))

            if start_date:
                query = query.filter(PurchaseOrder.order_date >= as_date(start_date))
            if end_date:
                query = query.filter(PurchaseOrder.order_date <= as_date(end_date))

            orders = query.all()

            if group_by not in ("supplier", "status", "date"):
                return {"success": True, "data": []}
            by_supplier = group_by == "supplier"
            field = "supplier_name" if by_supplier else group_by
            stats: dict[str, dict[str, Any]] = {}
            for order in orders:
                if by_supplier:
                    key = order.supplier.name if order.supplier else f"供应商{order.supplier_id}"
                elif group_by == "status":
                    key = order.status or "unknown"
                else:
                    key = _day(order.order_date)
                if key not in stats:
                    stats[key] = {field: key, "order_count": 0, "total_amount": 0}
                row = stats[key]
                row["order_count"] += 1
                row["total_amount"] += float(order.total_amount or 0)
                if by_supplier:
                    row["paid_amount"] = row.get("paid_amount", 0) + float(order.paid_amount or 0)

            result: dict[str, Any] = {"success": True, "data": list(stats.values())}
            if by_supplier:
                result["summary"] = {
                    "total_suppliers": len(stats),
                    "total_amount": sum(row["total_amount"] for row in stats.values()),
                }
            return result

    def get_inventory_transaction_report(
        self,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        transaction_type: str | None = None,
        product_id: int | None = None,
    ) -> dict[str, Any]:
        with get_db() as db:
            query = db.query(InventoryTransaction).options(
                joinedload(InventoryTransaction.product).load_only(Product.name),
                joinedload(InventoryTransaction.warehouse).load_only(Warehouse.name),
            )

            if start_date:
                query = query.filter(InventoryTransaction.transaction_date >= start_date)
            if end_date:
                query = query.filter(InventoryTransaction.transaction_date <= end_date)
            if transaction_type:
                query = query.filter(InventoryTransaction.transaction_type == transaction_type)
            if product_id:
                query = query.filter(InventoryTransaction.product_id == product_id)

            transactions = (
                query.order_by(InventoryTransaction.transaction_date.desc()).limit(1000).all()
            )

            result = []
            for t in transactions:
                result.append(
                    {
                        "id": t.id,
                        "transaction_type": t.transaction_type,
                        "product_name": t.product.name if t.product else None,
                        "warehouse_name": t.warehouse.name if t.warehouse else None,
                        "quantity": self._decimal_to_float(t.quantity),
                        "before_quantity": self._decimal_to_float(t.before_quantity),
                        "after_quantity": self._decimal_to_float(t.after_quantity),
                        "unit_price": self._decimal_to_float(t.unit_price),
                        "total_amount": self._decimal_to_float(t.total_amount),
                        "reference_type": t.reference_type,
                        "transaction_date": (
                            t.transaction_date.isoformat() if t.transaction_date else None
                        ),
                        "operator": t.operator,
                        "remark": t.remark,
                    }
                )

            return {"success": True, "data": result, "count": len(result)}

    def get_dashboard_summary(self) -> dict[str, Any]:
        with get_db() as db:
            today = datetime.now()
            month_start = today.date().replace(day=1)
            month_end = month_start.replace(day=monthrange(today.year, today.month)[1])

            product_count = db.query(func.count(Product.id)).scalar() or 0
            supplier_count = (
                db.query(func.count(Supplier.id)).filter(Supplier.status == "active").scalar() or 0
            )

            month_sales = (
                db.query(func.count(SalesOrder.id), func.sum(SalesOrder.total_amount))
                .filter(
                    SalesOrder.created_at.between(
                        datetime.combine(month_start, time.min), datetime.combine(month_end, time.max)
                    )
                )
                .first()
            )

            month_purchases = (
                db.query(func.count(PurchaseOrder.id), func.sum(PurchaseOrder.total_amount))
                .filter(PurchaseOrder.order_date.between(month_start, month_end))
                .first()
            )

            low_stock_count = (
                db.query(func.count(InventoryLedger.id))
                .filter(InventoryLedger.available_quantity <= 0)
                .scalar()
                or 0
            )

            pending_orders = (
                db.query(func.count(PurchaseOrder.id))
                .filter(PurchaseOrder.status.in_(["draft", "approved"]))
                .scalar()
                or 0
            )

            return {
                "success": True,
                "data": {
                    "product_count": product_count,
                    "supplier_count": supplier_count,
                    "monthly_sales": {
                        "order_count": month_sales[0] or 0,
                        "total_amount": self._decimal_to_float(month_sales[1]),
                    },
                    "monthly_purchases": {
                        "order_count": month_purchases[0] or 0,
                        "total_amount": self._decimal_to_float(month_purchases[1]),
                    },
                    "alerts": {"low_stock": low_stock_count, "pending_orders": pending_orders},
                },
            }

    def export_to_excel(
        self, report_type: str, data: list[dict[str, Any]], filename: str
    ) -> dict[str, Any]:
        return export_report_to_excel(report_type, data, filename)


# NEURO-DDD: 为 Services 层类添加 instrumentation
from app.neuro_bus.neuro_service_instrumentation import instrument_service_layer_class

instrument_service_layer_class(ReportService, "app.domain.shared_services.report_service")
