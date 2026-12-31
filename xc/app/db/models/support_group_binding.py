"""Customer support group identity metadata only; never a chat access grant."""
from sqlalchemy import Boolean, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.db.db_base import Base


class SupportGroupBinding(Base):
    __tablename__ = "support_group_bindings"
    __table_args__ = (
        UniqueConstraint("support_tenant_id", "provider", "provider_group_id", name="uq_support_group_identity"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    support_tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    customer_tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    customer_owner_id: Mapped[int] = mapped_column(Integer, nullable=False)
    market_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_group_id: Mapped[str] = mapped_column(String(160), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
