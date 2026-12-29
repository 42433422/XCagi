from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func as sql_func

from app.db.db_base import Base
from app.utils.records import public_record


class ServiceRequestStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    RESOLVED = "resolved"
    CLOSED = "closed"


class ServiceRequestPriority(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class ServiceRequest(Base):
    __tablename__ = "service_requests"

    __table_args__ = (Index("ix_service_request_owner", "owner_user_id", "owner_tenant_id"),)

    owner_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    owner_tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_instance_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_instance_name: Mapped[str] = mapped_column(String(128), nullable=False)
    request_type: Mapped[str] = mapped_column(String(64), nullable=False, default="general")
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ServiceRequestPriority.NORMAL.value
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ServiceRequestStatus.PENDING.value, index=True
    )
    response: Mapped[Optional[str]] = mapped_column(Text)
    responded_by: Mapped[Optional[str]] = mapped_column(String(64))
    responded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    extra_data: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now(), onupdate=sql_func.now()
    )

    to_dict = public_record(
        "id source_instance_id source_instance_name request_type title description priority "
        "status response responded_by responded_at extra_data created_at updated_at",
        dates="responded_at created_at updated_at",
    )


class ServiceBridgeConfig(Base):
    __tablename__ = "service_bridge_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    config_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    config_value: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(256))
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now(), onupdate=sql_func.now()
    )

    to_dict = public_record(
        "id config_key config_value description updated_at",
        dates="updated_at",
    )
