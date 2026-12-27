"""
Order 领域事件定义

包含订单生命周期中的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class OrderSubmittedEvent(DeclaredEvent):
    """订单提交事件"""

    event_type: str = "order.submitted"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("order_id", "customer_id", "items")


@dataclass
class OrderPaidEvent(DeclaredEvent):
    """订单支付事件"""

    event_type: str = "order.paid"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("order_id", "payment_id", "amount")


@dataclass
class OrderPaymentFailedEvent(DeclaredEvent):
    """订单支付失败事件"""

    event_type: str = "order.payment_failed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("order_id",)


@dataclass
class OrderFulfilledEvent(DeclaredEvent):
    """订单履行完成事件"""

    event_type: str = "order.fulfilled"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("order_id",)


@dataclass
class OrderShippedEvent(DeclaredEvent):
    """订单发货事件"""

    event_type: str = "order.shipped"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("order_id", "shipment_id", "tracking_number")


@dataclass
class OrderCancelledEvent(DeclaredEvent):
    """订单取消事件"""

    event_type: str = "order.cancelled"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("order_id",)


@dataclass
class OrderRefundedEvent(DeclaredEvent):
    """订单退款事件"""

    event_type: str = "order.refunded"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("order_id", "refund_id", "refund_amount")


@dataclass
class OrderItemUpdatedEvent(DeclaredEvent):
    """订单项更新事件"""

    event_type: str = "order.item_updated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("order_id", "item_id", "changes")


@dataclass
class OrderStatusChangedEvent(DeclaredEvent):
    """订单状态变更事件"""

    event_type: str = "order.status_changed"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("order_id", "old_status", "new_status")
