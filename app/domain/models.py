"""Business entities as plain immutable value objects (no ORM, no I/O)."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict

from app.domain.enums import (
    OrderStatus,
    TicketCategory,
    TicketPriority,
    TicketStatus,
)


class _Entity(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)


class Customer(_Entity):
    id: str
    name: str
    tier: str


class Order(_Entity):
    id: str
    customer_id: str
    status: OrderStatus
    total_amount: float
    currency: str
    created_at: datetime
    promised_delivery_date: date
    delivered_at: datetime | None = None
    # Free text from an external system: untrusted, may contain prompt-injection attempts.
    notes: str | None = None


class SupportTicket(_Entity):
    id: str
    customer_id: str
    order_id: str | None
    category: TicketCategory
    priority: TicketPriority
    status: TicketStatus
    subject: str
    description: str
    created_by: str
    created_at: datetime
    source_execution_id: str | None = None


class DelayedOrder(_Entity):
    order_id: str
    customer_id: str
    status: OrderStatus
    promised_delivery_date: date
    days_delayed: int
