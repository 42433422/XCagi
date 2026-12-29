from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func as sql_func

from app.db.db_base import Base
from app.db.mixins import TenantScopedMixin
from app.domain.approval.safe_dsl import should_trigger_condition
from app.utils.records import public_record


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    WITHDRAWN = "withdrawn"


class ApprovalNodeType(str, Enum):
    SERIAL = "serial"
    PARALLEL = "parallel"
    COUNTERSIGN = "countersign"
    OR_SIGN = "or_sign"


class ApprovalAction(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"
    TRANSFER = "transfer"
    DELEGATE = "delegate"
    WITHDRAW = "withdraw"
    CANCEL = "cancel"


class ApprovalFlow(Base):
    __tablename__ = "approval_flows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    flow_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    flow_name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    industry: Mapped[str] = mapped_column(String(64), default="通用")
    business_type: Mapped[str] = mapped_column(String(64), default="general", index=True)

    node_type: Mapped[str] = mapped_column(String(32), default=ApprovalNodeType.SERIAL.value)
    allow_transfer: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_delegate: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_withdraw: Mapped[bool] = mapped_column(Boolean, default=True)
    timeout_hours: Mapped[int] = mapped_column(Integer, default=48)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)

    created_by: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"))
    created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now(), onupdate=sql_func.now()
    )

    nodes: Mapped[list[ApprovalFlowNode]] = relationship(
        "ApprovalFlowNode", back_populates="flow", cascade="all, delete-orphan"
    )
    requests: Mapped[list[ApprovalRequest]] = relationship("ApprovalRequest", back_populates="flow")
    creator: Mapped[Optional[User]] = relationship("User", foreign_keys=[created_by])

    __table_args__ = (Index("idx_flow_key_active", "flow_key", "is_active"),)

    to_dict = public_record(
        "id flow_key flow_name description industry business_type node_type allow_transfer "
        "allow_delegate allow_withdraw timeout_hours is_active created_at nodes",
        dates="created_at",
        children="nodes",
        business_type=lambda row: row.business_type or "general",
    )


class ApprovalFlowNode(Base):
    __tablename__ = "approval_flow_nodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    flow_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("approval_flows.id", ondelete="CASCADE"), nullable=False, index=True
    )
    node_name: Mapped[str] = mapped_column(String(128), nullable=False)
    node_order: Mapped[int] = mapped_column(Integer, nullable=False)

    node_type: Mapped[str] = mapped_column(String(32), default=ApprovalNodeType.SERIAL.value)

    approver_type: Mapped[str] = mapped_column(String(32), nullable=False)
    approver_ids: Mapped[Optional[str]] = mapped_column(Text)
    min_approvals: Mapped[int] = mapped_column(Integer, default=1)

    condition_expression: Mapped[Optional[str]] = mapped_column(Text)
    condition_description: Mapped[Optional[str]] = mapped_column(String(256))

    timeout_hours: Mapped[Optional[int]] = mapped_column(Integer)
    timeout_action: Mapped[str] = mapped_column(String(32), default="notify")

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now(), onupdate=sql_func.now()
    )

    flow: Mapped[ApprovalFlow] = relationship("ApprovalFlow", back_populates="nodes")

    to_dict = public_record(
        "id flow_id node_name node_order node_type approver_type approver_ids min_approvals "
        "condition_expression condition_description timeout_hours timeout_action is_active",
        arrays="approver_ids",
    )

    def should_trigger(self, context: dict) -> bool:
        return should_trigger_condition(self, context)


class ApprovalRequest(TenantScopedMixin, Base):
    __tablename__ = "approval_requests"
    __table_args__ = (Index("ix_approval_requests_tenant_status", "tenant_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)

    flow_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("approval_flows.id"), nullable=False, index=True
    )
    business_type: Mapped[str] = mapped_column(String(64), nullable=False)
    business_id: Mapped[Optional[int]] = mapped_column(Integer)
    business_data: Mapped[Optional[str]] = mapped_column(Text)

    applicant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    applicant_name: Mapped[Optional[str]] = mapped_column(String(64))
    applicant_department: Mapped[Optional[str]] = mapped_column(String(64))

    title: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    current_node_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("approval_flow_nodes.id")
    )
    current_node_order: Mapped[int] = mapped_column(Integer, default=1)

    status: Mapped[str] = mapped_column(
        String(32), default=ApprovalStatus.PENDING.value, index=True
    )
    priority: Mapped[str] = mapped_column(String(16), default="normal")

    submitted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    rejected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    expired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    approved_by: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"))
    approved_by_name: Mapped[Optional[str]] = mapped_column(String(64))
    rejection_reason: Mapped[Optional[str]] = mapped_column(String(512))

    created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now(), onupdate=sql_func.now()
    )

    flow: Mapped[Optional[ApprovalFlow]] = relationship("ApprovalFlow", back_populates="requests")
    applicant: Mapped[Optional[User]] = relationship("User", foreign_keys=[applicant_id])
    current_node: Mapped[Optional[ApprovalFlowNode]] = relationship(
        "ApprovalFlowNode", foreign_keys=[current_node_id]
    )
    records: Mapped[list[ApprovalRecord]] = relationship(
        "ApprovalRecord", back_populates="request", cascade="all, delete-orphan"
    )
    approver: Mapped[Optional[User]] = relationship("User", foreign_keys=[approved_by])

    to_dict = public_record(
        "id tenant_id request_no flow_id flow_name business_type business_id business_data "
        "applicant_id applicant_name applicant_department title description current_node_id "
        "current_node_order current_node_name current_approvers status priority submitted_at "
        "approved_at rejected_at approved_by approved_by_name rejection_reason created_at",
        objects="business_data",
        dates="submitted_at approved_at rejected_at created_at",
        flow_name=lambda row: row.flow.flow_name if row.flow else None,
        current_node_name=lambda row: row.current_node.node_name if row.current_node else None,
        current_approvers=lambda row: (
            json.loads(row.current_node.approver_ids)
            if row.current_node and row.current_node.approver_ids else []
        ),
    )


class ApprovalRecord(TenantScopedMixin, Base):
    __tablename__ = "approval_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("approval_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    node_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("approval_flow_nodes.id"), nullable=False
    )
    node_name: Mapped[Optional[str]] = mapped_column(String(128))
    node_order: Mapped[Optional[int]] = mapped_column(Integer)

    approver_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    approver_name: Mapped[Optional[str]] = mapped_column(String(64))

    action: Mapped[str] = mapped_column(String(32), nullable=False)
    opinion: Mapped[Optional[str]] = mapped_column(Text)
    reject_reason: Mapped[Optional[str]] = mapped_column(String(512))

    transferred_from: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"))
    transferred_to: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"))
    delegate_user: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"))

    is_passed: Mapped[bool] = mapped_column(Boolean, default=False)

    action_time: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )
    deadline: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )

    request: Mapped[ApprovalRequest] = relationship("ApprovalRequest", back_populates="records")
    approver: Mapped[Optional[User]] = relationship("User", foreign_keys=[approver_id])

    __table_args__ = (
        Index("idx_request_node", "request_id", "node_order"),
        Index("ix_approval_records_tenant_request", "tenant_id", "request_id"),
    )

    to_dict = public_record(
        "id tenant_id request_id node_id node_name node_order approver_id approver_name action "
        "opinion reject_reason is_passed action_time deadline",
        dates="action_time deadline",
    )


class ApprovalDelegation(Base):
    __tablename__ = "approval_delegations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    delegator_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    delegate_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )

    flow_ids: Mapped[Optional[str]] = mapped_column(Text)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    reason: Mapped[Optional[str]] = mapped_column(String(512))

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=sql_func.now()
    )
    created_by: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"))

    delegator: Mapped[Optional[User]] = relationship("User", foreign_keys=[delegator_id])
    delegate: Mapped[Optional[User]] = relationship("User", foreign_keys=[delegate_id])

    to_dict = public_record(
        "id delegator_id delegator_name delegate_id delegate_name flow_ids start_time end_time "
        "reason is_active created_at",
        arrays="flow_ids",
        dates="start_time end_time created_at",
        delegator_name=lambda row: (
            row.delegator.display_name or row.delegator.username
            if row.delegator else None
        ),
        delegate_name=lambda row: (
            row.delegate.display_name or row.delegate.username
            if row.delegate else None
        ),
    )


from app.db.models.user import User
