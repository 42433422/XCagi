"""
订单域（OrderNeuroDomain）

订单领域事件：创建、更新、支付、发货、完成
"""

from decimal import Decimal

from app.neuro_bus.domains.domains_base import BuiltinDomain, DomainChannel, _registry_lock
from app.neuro_bus.domains.order_domain_handlers import register_order_domain_handlers
from app.neuro_bus.events.events_base import EventPriority


class OrderNeuroDomain(BuiltinDomain):
    """
    订单神经域

    事件：
    - order.created
    - order.updated
    - order.paid
    - order.shipped
    - order.completed
    - order.cancelled
    - order.refunded
    """

    domain_name = "order"
    default_channel = DomainChannel.RELIABLE

    def _setup_handlers(self):
        """设置默认处理器"""
        register_order_domain_handlers(self)

    def emit_order_created(
        self,
        order_id: str,
        customer_id: str,
        items: list,
        total_amount: Decimal,
    ) -> bool:
        # 样板路径入口：由 OrderAppService.create_order 成功后调用；非全域覆盖声明
        return self.emit(
            "order.created",
            priority=EventPriority.HIGH,
            payload={
                "order_id": order_id,
                "customer_id": customer_id,
                "items": items,
                "total_amount": str(total_amount),
                "item_count": len(items),
            },
        )

    def emit_order_paid(self, order_id: str, amount: Decimal, payment_method: str) -> bool:
        return self.emit(
            "order.paid",
            priority=EventPriority.HIGH,
            payload={
                "order_id": order_id,
                "amount": str(amount),
                "payment_method": payment_method,
            },
        )


_order_domain: OrderNeuroDomain | None = None


def get_order_domain() -> OrderNeuroDomain:
    global _order_domain
    # A legacy reset clears this reference. Always read the live registry on reuse.
    with _registry_lock:
        _order_domain = OrderNeuroDomain.registered(refresh=_order_domain is None)
        return _order_domain
