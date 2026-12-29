from __future__ import annotations

from typing import Optional

from sqlalchemy import Boolean, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.db_base import Base
from app.db.mixins import IntegerPrimaryKeyMixin, TenantScopedMixin, TimestampMixin
from app.utils.records import public_record


class PurchaseUnit(IntegerPrimaryKeyMixin, TimestampMixin, TenantScopedMixin, Base):
    __tablename__ = "purchase_units"
    __table_args__ = (
        UniqueConstraint("tenant_id", "unit_name", name="uq_purchase_units_tenant_name"),
    )
    unit_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    contact_person: Mapped[Optional[str]] = mapped_column(String(100))
    contact_phone: Mapped[Optional[str]] = mapped_column(String(50))
    address: Mapped[Optional[str]] = mapped_column(String(500))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # tenant_id 由 TenantScopedMixin 提供（多租户数据隔离作用域）

    to_dict = public_record(
        "id customer_name contact_person contact_phone contact_address version created_at "
        "updated_at",
        dates="created_at updated_at",
        customer_name=lambda row: row.unit_name,
        contact_person=lambda row: row.contact_person or "",
        contact_phone=lambda row: row.contact_phone or "",
        contact_address=lambda row: row.address or "",
        version=lambda row: int(row.version or 1),
    )


Customer = PurchaseUnit
