"""
Payment 领域事件定义

包含支付生命周期中的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class PaymentCreatedEvent(DeclaredEvent):
    """支付创建事件"""

    event_type: str = "payment.created"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("payment_id", "order_id", "amount", "payment_method")


@dataclass
class PaymentCompletedEvent(DeclaredEvent):
    """支付完成事件"""

    event_type: str = "payment.completed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("payment_id", "transaction_id", "paid_amount")


@dataclass
class PaymentFailedEvent(DeclaredEvent):
    """支付失败事件"""

    event_type: str = "payment.failed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("payment_id", "error_code", "error_message")


@dataclass
class PaymentRefundedEvent(DeclaredEvent):
    """支付退款事件"""

    event_type: str = "payment.refunded"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("payment_id", "refund_id", "refund_amount", "reason")


@dataclass
class PaymentMethodChangedEvent(DeclaredEvent):
    """支付方式变更事件"""

    event_type: str = "payment.method_changed"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("payment_id", "old_method", "new_method")


@dataclass
class PaymentNotificationSentEvent(DeclaredEvent):
    """支付通知发送事件"""

    event_type: str = "payment.notification_sent"
    priority: EventPriority = EventPriority.LOW
    _fields = ("payment_id", "notification_type", "recipient")
