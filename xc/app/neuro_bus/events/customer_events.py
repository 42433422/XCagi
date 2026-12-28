"""
Customer 领域事件定义

包含客户生命周期中的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class CustomerRegisteredEvent(DeclaredEvent):
    """客户注册事件"""

    event_type: str = "customer.registered"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("customer_id", "contact_info")


@dataclass
class CustomerUpdatedEvent(DeclaredEvent):
    """客户信息更新事件"""

    event_type: str = "customer.updated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("customer_id",)


@dataclass
class CustomerDeactivatedEvent(DeclaredEvent):
    """客户停用事件"""

    event_type: str = "customer.deactivated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("customer_id",)


@dataclass
class CustomerPurchaseUnitBoundEvent(DeclaredEvent):
    """客户绑定购买单位事件"""

    event_type: str = "customer.purchase_unit_bound"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("customer_id", "purchase_unit")


@dataclass
class CustomerPreferenceUpdatedEvent(DeclaredEvent):
    """客户偏好更新事件"""

    event_type: str = "customer.preference_updated"
    priority: EventPriority = EventPriority.LOW
    _fields = ("customer_id",)


@dataclass
class CustomerCreditLimitChangedEvent(DeclaredEvent):
    """客户信用额度变更事件"""

    event_type: str = "customer.credit_limit_changed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("customer_id", "old_limit", "new_limit")
