from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, Numeric, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.db.mixins import TenantScopedMixin
from app.utils.records import public_record
from app.utils.time import utc_now_naive


class FinancialTransaction(TenantScopedMixin, Base):
    __tablename__ = "financial_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    transaction_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")

    reference_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reference_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # 复式记账关联（Odoo 吸收：流水升级为记账凭证关联）
    journal_entry_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)

    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    transaction_date: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now_naive, index=True
    )
    due_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)

    counterparty_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    counterparty_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    created_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now_naive, onupdate=utc_now_naive
    )

    __table_args__ = (
        Index("ix_fin_txn_type_date", "transaction_type", "transaction_date"),
        Index("ix_fin_txn_ref", "reference_type", "reference_id"),
        Index(
            "uq_fin_txn_business_ref",
            "tenant_id",
            "transaction_type",
            "reference_type",
            "reference_id",
            unique=True,
            sqlite_where=text("reference_type IS NOT NULL AND reference_id IS NOT NULL"),
            postgresql_where=text("reference_type IS NOT NULL AND reference_id IS NOT NULL"),
        ),
    )

    to_dict = public_record(
        "id transaction_type amount currency reference_type reference_id journal_entry_id "
        "description transaction_date due_date status counterparty_name counterparty_id "
        "created_by created_at updated_at",
        dates="transaction_date due_date created_at updated_at",
        amount=lambda row: float(row.amount) if row.amount is not None else None,
    )
