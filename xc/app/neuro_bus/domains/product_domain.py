"""
产品域（ProductNeuroDomain）

产品领域事件：创建、更新、价格变动、删除
"""

import logging
from decimal import Decimal

from app.neuro_bus.domains.domains_base import BuiltinDomain, DomainChannel
from app.neuro_bus.events.events_base import EventPriority
from app.neuro_bus.neuro_trace_config import bump_domain_handler_metric

logger = logging.getLogger(__name__)


class ProductNeuroDomain(BuiltinDomain):
    """
    产品神经域

    事件：
    - product.created
    - product.updated
    - product.price_changed
    - product.deleted
    - product.archived
    """

    domain_name = "product"
    default_channel = DomainChannel.STANDARD

    def _setup_handlers(self):
        @self.on("product.price_changed", priority=2)
        async def on_price_changed(event):
            product_id = event.payload.get("product_id")
            old_price = event.payload.get("old_price")
            new_price = event.payload.get("new_price")
            logger.info("Price changed: %s %s -> %s", product_id, old_price, new_price)
            bump_domain_handler_metric("product.price_changed")

    def emit_product_created(
        self,
        product_id: str,
        name: str,
        category: str,
        initial_price: Decimal,
    ) -> bool:
        return self.emit(
            "product.created",
            priority=EventPriority.NORMAL,
            payload={
                "product_id": product_id,
                "name": name,
                "category": category,
                "initial_price": str(initial_price),
            },
        )

    def emit_price_changed(
        self,
        product_id: str,
        old_price: Decimal,
        new_price: Decimal,
        reason: str = "",
    ) -> bool:
        return self.emit(
            "product.price_changed",
            priority=EventPriority.NORMAL,
            payload={
                "product_id": product_id,
                "old_price": str(old_price),
                "new_price": str(new_price),
                "reason": reason,
            },
        )


def get_product_domain() -> ProductNeuroDomain:
    return ProductNeuroDomain.registered()
