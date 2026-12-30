"""Order reservation, deduction, and restock operations."""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from app.db.models.inventory import InventoryLedger, InventoryTransaction
from app.db.session import get_db
from app.domain.shared_services.inventory_movements import _commit_stock_change
from app.domain.shared_services.inventory_warehouses import _facade
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger("app.domain.shared_services.inventory_service")


def _order_quantity(value: Any) -> Decimal | None:
    try:
        quantity = Decimal(str(value))
        if (
            not quantity.is_finite()
            or quantity <= 0
            or quantity != quantity.quantize(Decimal("0.0001"))
        ):
            return None
        return quantity
    except (ValueError, TypeError, InvalidOperation):
        return None


def _order_ledger_cas(
    db: Any,
    ledger: InventoryLedger,
    *,
    physical_delta: Decimal,
    available_delta: Decimal,
    reserved_delta: Decimal,
    now: datetime,
) -> bool:
    """Same tenant-scoped stock row and observed version for all order movements."""
    physical = Decimal(str(ledger.quantity or 0))
    available = Decimal(str(ledger.available_quantity or 0))
    reserved = Decimal(str(ledger.reserved_quantity or 0))
    if physical != available + reserved or min(physical, available, reserved) < 0:
        return False
    new_physical = physical + physical_delta
    new_available = available + available_delta
    new_reserved = reserved + reserved_delta
    if (
        min(new_physical, new_available, new_reserved) < 0
        or new_physical != new_available + new_reserved
    ):
        return False
    return _commit_stock_change(
        db, InventoryLedger, ledger, physical, available, reserved,
        {
            InventoryLedger.quantity: new_physical,
            InventoryLedger.available_quantity: new_available,
            InventoryLedger.reserved_quantity: new_reserved,
            InventoryLedger.updated_at: now,
        },
    )


_ZERO = Decimal("0")
_OrderAction = Literal["reserve", "out", "release", "return"]
# Quantity label, commit conflict, owned-session failure label.
_MESSAGES = {
    "reserve": ("预留", "库存已并发变化或账实不一致，未预留", "按单预留"),
    "out": ("扣减", "库存已并发变化或账实不一致，未出库", "按单扣减"),
    "release": ("释放", "预留已并发变化或账实不一致，无法释放", "释放预留"),
    "return": ("回补", "退货库存已并发变化或账实不一致，未回补", "按单回补"),
}


def _post_order(
    action: _OrderAction, product_id: int, warehouse_id: int, quantity: float,
    sales_order_id: int, sales_order_item_id: int, batch_no: str | None,
    location_id: int | None, operator: str | None, remark: str | None, db: Any,
) -> dict[str, Any]:
    label, conflict, failure = _MESSAGES[action]
    qty = _order_quantity(quantity)
    if qty is None:
        return {"success": False, "message": f"{label}数量必须大于 0"}
    # Preserve the direct model and session bindings used for releases.
    model = InventoryLedger if action == "release" else _facade().InventoryLedger

    def post(session: Any, amount: Decimal) -> dict[str, Any]:
        rows = session.query(model).filter(
            model.product_id == product_id,
            model.warehouse_id == warehouse_id,
            model.batch_no == batch_no,
        )
        if location_id is not None:
            rows = rows.filter(model.location_id == location_id)
        ledger = rows.first()
        if not ledger and action != "return":
            return {"success": False, "message": "库存台账记录不存在"}

        if action == "reserve":
            if Decimal(str(ledger.available_quantity or 0)) < amount:
                return {"success": False, "message": "可用库存不足，无法预留"}
            physical, reserved = _ZERO, amount
        elif action == "release":
            if Decimal(str(ledger.reserved_quantity or 0)) < amount:
                return {"success": False, "message": "预留数量不足，无法释放"}
            physical, reserved = _ZERO, -amount
        elif action == "out":
            from app.db.models.sales import SalesOrderItem

            item = (
                session.query(SalesOrderItem)
                .filter(
                    SalesOrderItem.id == sales_order_item_id,
                    SalesOrderItem.order_id == sales_order_id,
                    SalesOrderItem.product_id == product_id,
                    SalesOrderItem.tenant_id == ledger.tenant_id,
                )
                .first()
            )
            if item is None:
                return {"success": False, "message": "销售订单和出库明细身份不匹配"}
            item_reserved = Decimal(str(item.reserved_quantity or 0))
            consume_reserved = min(amount, item_reserved)
            if consume_reserved > 0:
                # A single sales item can currently aggregate multiple lots.
                # No lot-level outstanding balance exists: fail closed instead
                # of consuming another customer's reservation from this ledger.
                reserves = (
                    session.query(InventoryTransaction.ledger_id)
                    .filter(
                        InventoryTransaction.sales_order_item_id == item.id,
                        InventoryTransaction.transaction_type == "reserve",
                    )
                    .distinct()
                    .all()
                )
                if not reserves or {r[0] for r in reserves} != {ledger.id}:
                    return {
                        "success": False,
                        "message": "无法唯一定位该订单预留库存，拒绝跨批次扣减",
                    }
            free_needed = amount - consume_reserved
            available = Decimal(str(ledger.available_quantity or 0))
            held = Decimal(str(ledger.reserved_quantity or 0))
            if available < free_needed or held < consume_reserved:
                return {"success": False, "message": "本单预留或剩余可用库存不足，无法出库"}
            physical, reserved = -amount, -consume_reserved
        else:
            physical, reserved = amount, _ZERO

        now = datetime.now()
        before = Decimal(str(ledger.quantity or 0)) if ledger else _ZERO
        if not ledger:
            ledger = model(
                product_id=product_id, warehouse_id=warehouse_id, location_id=location_id,
                batch_no=batch_no, quantity=amount, available_quantity=amount,
                reserved_quantity=_ZERO, unit="个", in_date=now.date(), created_at=now, updated_at=now,
            )
            session.add(ledger)
        elif not _order_ledger_cas(
            session, ledger, physical_delta=physical, reserved_delta=reserved,
            available_delta=physical - reserved, now=now,
        ):
            return {"success": False, "message": conflict}
        session.flush()
        transaction = InventoryTransaction if action == "release" else _facade().InventoryTransaction
        after = Decimal(str(ledger.quantity if action == "out" else ledger.quantity or 0))
        session.add(transaction(
            ledger_id=ledger.id,
            transaction_type=action,
            product_id=product_id,
            warehouse_id=warehouse_id,
            location_id=location_id,
            batch_no=batch_no,
            quantity=physical,
            before_quantity=after if action in {"reserve", "release"} else before,
            after_quantity=after,
            ordered_quantity=amount if action in {"reserve", "out"} else _ZERO,
            delivered_quantity=amount if action == "out" else _ZERO,
            sales_order_id=sales_order_id,
            sales_order_item_id=sales_order_item_id,
            reference_type="sale_delivery" if action == "out" else f"sale_{action}",
            reference_id=sales_order_id,
            transaction_date=now,
            operator=operator,
            remark=remark,
            created_at=now,
        ))
        balance = "reserved_quantity" if action in {"reserve", "release"} else "quantity"
        value, free = getattr(ledger, balance), ledger.available_quantity
        return {
            "success": True,
            "ledger_id": ledger.id,
            balance: float(value or 0) if action == "return" else float(value),
            "available_quantity": float(free or 0) if action == "return" else float(free),
        }

    if db is not None:
        return post(db, qty)
    open_db = get_db if action == "release" else _facade().get_db
    with open_db() as session:
        try:
            result = post(session, qty)
            if result["success"]:
                session.commit()
            return result
        except RECOVERABLE_ERRORS as exc:
            session.rollback()
            log = logger if action == "release" else _facade().logger
            log.error(f"{failure}失败: %s", exc)
            return {"success": False, "message": str(exc)}


class InventoryOrdersMixin:
    def reserve_for_order(
        self,
        product_id: int,
        warehouse_id: int,
        quantity: float,
        *,
        sales_order_id: int,
        sales_order_item_id: int,
        batch_no: str | None = None,
        location_id: int | None = None,
        operator: str | None = None,
        remark: str | None = None,
        db: Any = None,
    ) -> dict[str, Any]:
        """按单预留：将可用库存转入 reserved，并写一条 reserve 流水（stock move）。"""
        return _post_order(
            "reserve", product_id, warehouse_id, quantity, sales_order_id, sales_order_item_id,
            batch_no, location_id, operator, remark, db,
        )

    def deduct_for_order(
        self,
        product_id: int,
        warehouse_id: int,
        quantity: float,
        *,
        sales_order_id: int,
        sales_order_item_id: int,
        batch_no: str | None = None,
        location_id: int | None = None,
        operator: str | None = None,
        remark: str | None = None,
        db: Any = None,
    ) -> dict[str, Any]:
        """按单扣减：发货时真实扣减库存并消耗对应预留，写一条 out 流水（stock move）。"""
        return _post_order(
            "out", product_id, warehouse_id, quantity, sales_order_id, sales_order_item_id,
            batch_no, location_id, operator, remark, db,
        )

    def release_for_order(
        self,
        product_id: int,
        warehouse_id: int,
        quantity: float,
        *,
        sales_order_id: int,
        sales_order_item_id: int,
        batch_no: str | None = None,
        location_id: int | None = None,
        operator: str | None = None,
        remark: str | None = None,
        db: Any = None,
    ) -> dict[str, Any]:
        """取消未履约预留：把 reserved 退回 available，库存数量不变。"""
        return _post_order(
            "release", product_id, warehouse_id, quantity, sales_order_id, sales_order_item_id,
            batch_no, location_id, operator, remark, db,
        )

    def restock_for_order(
        self,
        product_id: int,
        warehouse_id: int,
        quantity: float,
        *,
        sales_order_id: int,
        sales_order_item_id: int,
        batch_no: str | None = None,
        location_id: int | None = None,
        operator: str | None = None,
        remark: str | None = None,
        db: Any = None,
    ) -> dict[str, Any]:
        """按单回补：退货生成反向 move 并把库存加回 available，写一条 return 流水。"""
        return _post_order(
            "return", product_id, warehouse_id, quantity, sales_order_id, sales_order_item_id,
            batch_no, location_id, operator, remark, db,
        )
