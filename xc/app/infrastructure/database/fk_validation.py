"""跨数据库外键验证服务

提供应用层的外键约束验证，解决 SQLite 跨数据库外键无法生效的问题。
当迁移到 PostgreSQL 统一 schema 后，可以改用数据库级外键约束。
"""

import logging

from app.db import SessionLocal
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


class ForeignKeyValidator:
    """外键验证器 - 应用级外键约束检查"""

    def __init__(self):
        self._valid_unit_ids: set[int] | None = None
        self._cache_ttl = 60  # 缓存60秒

    @staticmethod
    def _exists(value: int | None, entity: str, field: str, query: str) -> bool:
        if value is None:
            return True
        if not isinstance(value, int) or value <= 0:
            suffix = " (must be positive integer)" if field == "unit_id" else ""
            logger.warning("Invalid %s format: %s%s", field, value, suffix)
            return False
        try:
            with SessionLocal() as db:
                from sqlalchemy import text

                exists = db.execute(text(query), {field: value}).fetchone() is not None
                if not exists:
                    logger.warning("Foreign key violation: %ss.id=%s does not exist", entity, value)
                return exists
        except RECOVERABLE_ERRORS as exc:
            # Retain the existing cross-database policy on unavailable storage.
            logger.error("Failed to validate %s FK: %s", entity, exc)
            return True

    def validate_purchase_unit_exists(self, unit_id: int | None) -> bool:
        return self._exists(
            unit_id,
            "purchase_unit",
            "unit_id",
            "SELECT 1 FROM purchase_units WHERE id = :unit_id LIMIT 1",
        )

    def validate_product_exists(self, product_id: int | None) -> bool:
        return self._exists(
            product_id,
            "product",
            "product_id",
            "SELECT 1 FROM products WHERE id = :product_id LIMIT 1",
        )

    def validate_customer_exists(self, customer_id: int | None) -> bool:
        return self._exists(
            customer_id,
            "customer",
            "customer_id",
            "SELECT 1 FROM customers WHERE id = :customer_id LIMIT 1",
        )


# 全局验证器实例
_fk_validator: ForeignKeyValidator | None = None


def get_fk_validator() -> ForeignKeyValidator:
    """获取外键验证器单例"""
    global _fk_validator
    if _fk_validator is None:
        _fk_validator = ForeignKeyValidator()
    return _fk_validator


def validate_shipment_unit_id(unit_id: int | None) -> bool:
    """
    验证出货记录的单位ID是否有效

    这是 ShipmentRecord.unit_id 的外键验证入口
    """
    return get_fk_validator().validate_purchase_unit_exists(unit_id)
