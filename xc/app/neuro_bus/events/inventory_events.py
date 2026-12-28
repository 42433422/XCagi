"""
Inventory 领域事件定义

包含库存管理中的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class InventoryStockChangedEvent(DeclaredEvent):
    """库存变动事件"""

    event_type: str = "inventory.stock_changed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("product_id", "warehouse_id", "quantity_delta", "reason")


@dataclass
class InventoryLowStockAlertEvent(DeclaredEvent):
    """库存不足预警事件"""

    event_type: str = "inventory.low_stock_alert"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("product_id", "current_stock", "threshold")


@dataclass
class InventoryStockInEvent(DeclaredEvent):
    """入库事件"""

    event_type: str = "inventory.stock_in"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("product_id", "warehouse_id", "quantity", "batch_no")


@dataclass
class InventoryStockOutEvent(DeclaredEvent):
    """出库事件"""

    event_type: str = "inventory.stock_out"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("product_id", "warehouse_id", "quantity", "reference_id")


@dataclass
class InventoryTransferEvent(DeclaredEvent):
    """库存调拨事件"""

    event_type: str = "inventory.transfer"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("product_id", "from_warehouse", "to_warehouse", "quantity")


@dataclass
class InventoryCheckCompletedEvent(DeclaredEvent):
    """库存盘点完成事件"""

    event_type: str = "inventory.check_completed"
    priority: EventPriority = EventPriority.LOW
    _fields = ("warehouse_id", "check_date", "differences")
