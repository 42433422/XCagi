"""
Product 领域事件定义

包含产品生命周期中的所有领域事件。
"""

from typing import Any

from app.neuro_bus.events.events_base import EventPriority, ValidatedEvent


class _ProductEvent(ValidatedEvent):
    event_type = "product.unknown"
    priority = EventPriority.NORMAL


class ProductCreatedEvent(_ProductEvent):
    """产品创建事件"""

    event_type: str = "product.created"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("product_id", "unit_name", "product_name")


class ProductUpdatedEvent(_ProductEvent):
    """产品更新事件"""

    event_type: str = "product.updated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("product_id",)


class ProductDeletedEvent(_ProductEvent):
    """产品删除事件（软删除）"""

    event_type: str = "product.deleted"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("product_id",)


class ProductImportedEvent(_ProductEvent):
    """批量产品导入事件"""

    event_type: str = "product.imported"
    priority: EventPriority = EventPriority.LOW  # 批量导入优先级较低
    _fields = ("unit_name",)


class ProductPriceChangedEvent(_ProductEvent):
    """产品价格变更事件"""

    event_type: str = "product.price_changed"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("product_id", "old_price", "new_price")


class ProductCacheInvalidatedEvent(_ProductEvent):
    """产品缓存失效事件"""

    event_type: str = "product.cache_invalidated"
    priority: EventPriority = EventPriority.HIGH  # 缓存失效需要快速处理
    _fields = ("product_id", "unit_name")
    _any_of = True


# 事件处理器注册表
PRODUCT_EVENT_HANDLERS: dict[str, list[Any]] = {
    "product.created": [],
    "product.updated": [],
    "product.deleted": [],
    "product.imported": [],
    "product.price_changed": [],
    "product.cache_invalidated": [],
}


def register_product_handler(event_type: str, handler):
    """注册产品事件处理器"""
    if event_type in PRODUCT_EVENT_HANDLERS:
        PRODUCT_EVENT_HANDLERS[event_type].append(handler)
    else:
        raise ValueError(f"未知的产品事件类型: {event_type}")
