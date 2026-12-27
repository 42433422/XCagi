"""
Material 领域事件定义

包含物料管理的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class MaterialCreatedEvent(DeclaredEvent):
    """物料创建事件"""

    event_type: str = "material.created"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("material_id", "material_name", "material_code")


@dataclass
class MaterialUpdatedEvent(DeclaredEvent):
    """物料更新事件"""

    event_type: str = "material.updated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("material_id",)


@dataclass
class MaterialStockInEvent(DeclaredEvent):
    """物料入库事件"""

    event_type: str = "material.stock_in"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("material_id", "warehouse_id", "quantity", "batch_no")


@dataclass
class MaterialStockOutEvent(DeclaredEvent):
    """物料出库事件"""

    event_type: str = "material.stock_out"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("material_id", "warehouse_id", "quantity", "usage_purpose")


@dataclass
class MaterialLowStockAlertEvent(DeclaredEvent):
    """物料库存预警事件"""

    event_type: str = "material.low_stock_alert"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("material_id", "current_stock", "safety_stock")


@dataclass
class MaterialSupplierChangedEvent(DeclaredEvent):
    """物料供应商变更事件"""

    event_type: str = "material.supplier_changed"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("material_id", "old_supplier", "new_supplier")
