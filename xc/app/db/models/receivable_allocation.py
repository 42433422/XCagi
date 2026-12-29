from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.db_base import Base
from app.db.mixins import IntegerPrimaryKeyMixin, TenantScopedMixin, TimestampMixin
from app.utils.records import public_record

RECEIVABLE_STATUS_UNPAID = "unpaid"
RECEIVABLE_STATUS_PARTIAL = "partial"
RECEIVABLE_STATUS_PAID = "paid"
RECEIVABLE_STATUS_REFUNDED = "refunded"
RECEIVABLE_STATUS_VALUES = {
    RECEIVABLE_STATUS_UNPAID,
    RECEIVABLE_STATUS_PARTIAL,
    RECEIVABLE_STATUS_PAID,
    RECEIVABLE_STATUS_REFUNDED,
}


class ReceivableAllocation(IntegerPrimaryKeyMixin, TimestampMixin, TenantScopedMixin, Base):
    """Order-scoped receipt identity; equal amounts are not duplicate identities."""

    __tablename__ = "receivable_allocations"
    __table_args__ = (
        Index("uq_receivable_order_request", "sales_order_id", "request_key", unique=True),
        CheckConstraint(
            "status IN ('unpaid', 'partial', 'paid', 'refunded')",
            name="ck_receivable_allocations_status_valid",
        ),
        CheckConstraint(
            "COALESCE(amount, 0) >= 0", name="ck_receivable_allocations_amount_non_negative"
        ),
        CheckConstraint(
            "COALESCE(allocated_amount, 0) >= 0",
            name="ck_receivable_allocations_allocated_amount_non_negative",
        ),
        CheckConstraint(
            "COALESCE(allocated_amount, 0) <= COALESCE(amount, 0)",
            name="ck_receivable_allocations_allocated_le_amount",
        ),
    )
    sales_order_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("sales_orders.id"), nullable=True, index=True
    )
    journal_entry_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("journal_entries.id"), nullable=True, index=True
    )
    line_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("journal_entry_lines.id"), nullable=True, index=True
    )
    amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 2), default=0)
    allocated_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 2), default=0)
    status: Mapped[str] = mapped_column(String(20), default="unpaid", index=True)
    reference_type: Mapped[Optional[str]] = mapped_column(String(64))
    reference_id: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    # NULL denotes a legacy/unkeyed payment. Never infer identity from its amount.
    request_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    request_fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reversed_of_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("receivable_allocations.id", name="fk_receivable_allocations_reversed_of_id"),
        nullable=True,
        index=True,
    )
    allocated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    sales_order: Mapped[Optional[object]] = relationship("SalesOrder")
    journal_entry: Mapped[Optional[object]] = relationship("JournalEntry")

    to_dict = public_record(
        "id sales_order_id journal_entry_id line_id amount allocated_amount status "
        "reference_type reference_id reversed_of_id allocated_at created_at",
        numbers="amount allocated_amount",
        dates="allocated_at created_at",
    )
