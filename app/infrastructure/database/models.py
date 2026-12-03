"""SQLAlchemy 2.x ORM models.

Types are portable (String ids, JSON, timezone-aware datetimes via UTCDateTime) so the
same schema runs on PostgreSQL in production and on SQLite in fast unit tests.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """Stores UTC; always returns timezone-aware datetimes (SQLite drops tzinfo)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetimes are not allowed")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSON, list[Any]: JSON}


# ------------------------------------------------------------------------ business data
class CustomerRow(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320))  # PII: never sent to the model
    tier: Mapped[str] = mapped_column(String(20), default="standard")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class OrderRow(Base):
    __tablename__ = "orders"
    __table_args__ = (Index("ix_orders_customer_status", "customer_id", "status"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20))
    total_amount: Mapped[float] = mapped_column(Numeric(12, 2, asdecimal=False))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    promised_delivery_date: Mapped[date] = mapped_column(Date())
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text(), nullable=True)


class SupportTicketRow(Base):
    __tablename__ = "support_tickets"
    __table_args__ = (Index("ix_tickets_customer", "customer_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"))
    order_id: Mapped[str | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), nullable=True
    )
    category: Mapped[str] = mapped_column(String(30))
    priority: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20))
    subject: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text())
    created_by: Mapped[str] = mapped_column(String(100))
    source_execution_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Set while the ticket is open, NULL once closed: the unique index enforces
    # "one open ticket per (customer, order, category)" even under concurrent writers.
    open_dedup_key: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


# --------------------------------------------------------------------------- agent data
class AgentExecutionRow(Base):
    __tablename__ = "agent_executions"
    __table_args__ = (
        UniqueConstraint(
            "principal_subject", "request_idempotency_key", name="uq_exec_request_key"
        ),
        Index("ix_exec_created", "created_at"),
        Index("ix_exec_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    instruction: Mapped[str] = mapped_column(Text())
    status: Mapped[str] = mapped_column(String(30))
    principal_subject: Mapped[str] = mapped_column(String(100))
    principal: Mapped[dict[str, Any]] = mapped_column(JSON())  # subject/roles/permissions only
    request_idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    llm_provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(100))
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSON(), nullable=True)
    state: Mapped[dict[str, Any]] = mapped_column(JSON(), default=dict)
    final_response: Mapped[dict[str, Any] | None] = mapped_column(JSON(), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON(), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean(), default=False)
    iterations: Mapped[int] = mapped_column(Integer(), default=0)
    llm_calls: Mapped[int] = mapped_column(Integer(), default=0)
    tool_calls: Mapped[int] = mapped_column(Integer(), default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer(), default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer(), default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float(), default=0.0)
    llm_latency_ms: Mapped[float] = mapped_column(Float(), default=0.0)
    tool_latency_ms: Mapped[float] = mapped_column(Float(), default=0.0)
    duration_ms: Mapped[float] = mapped_column(Float(), default=0.0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class AgentExecutionStepRow(Base):
    __tablename__ = "agent_execution_steps"
    __table_args__ = (UniqueConstraint("execution_id", "sequence", name="uq_step_sequence"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    execution_id: Mapped[str] = mapped_column(
        ForeignKey("agent_executions.id", ondelete="CASCADE"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer())
    node: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(30))
    summary: Mapped[str] = mapped_column(String(500))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON(), default=dict)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    duration_ms: Mapped[float] = mapped_column(Float(), default=0.0)


class ToolExecutionRow(Base):
    __tablename__ = "tool_executions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    execution_id: Mapped[str] = mapped_column(
        ForeignKey("agent_executions.id", ondelete="CASCADE"), index=True
    )
    call_id: Mapped[str] = mapped_column(String(128))
    tool: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON())
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    risk_level: Mapped[str] = mapped_column(String(10))
    approval_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(String(20))
    output: Mapped[dict[str, Any] | None] = mapped_column(JSON(), nullable=True)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON(), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer(), default=0)
    duration_ms: Mapped[float] = mapped_column(Float(), default=0.0)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class ApprovalRequestRow(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (Index("ix_approval_exec_status", "execution_id", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    execution_id: Mapped[str] = mapped_column(ForeignKey("agent_executions.id", ondelete="CASCADE"))
    call_id: Mapped[str] = mapped_column(String(128))
    tool: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON())
    # Binds the decision to these exact arguments: a changed action needs a new approval.
    action_fingerprint: Mapped[str] = mapped_column(String(64))
    risk_level: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20))
    requested_by: Mapped[str] = mapped_column(String(100))
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class AgentMemoryRow(Base):
    __tablename__ = "agent_memories"
    __table_args__ = (UniqueConstraint("scope", "key", name="uq_memory_scope_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    scope: Mapped[str] = mapped_column(String(100), index=True)
    key: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(30))
    value: Mapped[dict[str, Any]] = mapped_column(JSON())
    source_execution_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class AuditEventRow(Base):
    """Append-only. The application never updates or deletes these rows."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_execution", "execution_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(60))
    execution_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    resource_type: Mapped[str] = mapped_column(String(40))
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(20))
    details: Mapped[dict[str, Any]] = mapped_column(JSON(), default=dict)
