"""
Shipment 领域事件定义

包含发货单生命周期中的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class ShipmentCreatedEvent(DeclaredEvent):
    """发货单创建事件"""

    event_type: str = "shipment.created"
    priority: EventPriority = EventPriority.HIGH  # 创建是高频核心操作
    _fields = ("shipment_id", "unit_name")


@dataclass
class ShipmentItemAddedEvent(DeclaredEvent):
    """发货单添加产品事件"""

    event_type: str = "shipment.item_added"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("shipment_id", "product_id", "quantity")


@dataclass
class ShipmentPrintedEvent(DeclaredEvent):
    """发货单打印事件"""

    event_type: str = "shipment.printed"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("shipment_id",)


@dataclass
class ShipmentCancelledEvent(DeclaredEvent):
    """发货单取消事件"""

    event_type: str = "shipment.cancelled"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("shipment_id",)


@dataclass
class ShipmentDeletedEvent(DeclaredEvent):
    """发货单删除事件"""

    event_type: str = "shipment.deleted"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("shipment_id",)


@dataclass
class ShipmentExportedEvent(DeclaredEvent):
    """发货单导出事件"""

    event_type: str = "shipment.exported"
    priority: EventPriority = EventPriority.LOW  # 导出是后台操作
    _fields = ("file_path",)


# 发货单相关库存事件
@dataclass
class ShipmentInventoryDeductedEvent(DeclaredEvent):
    """发货单库存扣减事件"""

    event_type: str = "shipment.inventory_deducted"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("shipment_id", "items")
