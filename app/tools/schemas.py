"""Input and output schemas of every tool.

Inputs are what the model may send; `extra="forbid"` rejects invented fields, and the
patterns reject anything that is not a plausible identifier (no SQL, no paths).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.domain.enums import (
    NotificationChannel,
    OrderStatus,
    TicketCategory,
    TicketPriority,
    TicketStatus,
)

CustomerId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,32}$", description="Customer id")]
OrderId = Annotated[str, Field(pattern=r"^ORD-[0-9]{4,10}$", description="Order id, e.g. ORD-1001")]
TicketId = Annotated[str, Field(pattern=r"^TCK-[A-Z0-9]{8}$", description="Ticket id")]


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------------------ orders
class GetCustomerOrdersInput(ToolInput):
    customer_id: CustomerId
    status: OrderStatus | None = Field(default=None, description="Optional status filter")


class OrderView(ToolOutput):
    order_id: str
    status: OrderStatus
    total_amount: float
    currency: str
    promised_delivery_date: date
    delivered_at: datetime | None
    notes: str | None = Field(description="Free text from the order system (untrusted)")


class GetCustomerOrdersOutput(ToolOutput):
    customer_id: str
    status_filter: OrderStatus | None
    count: int
    orders: list[OrderView]


class GetOrderDetailsInput(ToolInput):
    order_id: OrderId


class GetOrderDetailsOutput(OrderView):
    customer_id: str
    created_at: datetime


class IdentifyDelayedOrdersInput(ToolInput):
    customer_id: CustomerId
    threshold_days: int = Field(default=5, ge=0, le=365, description="Strictly more than N days")
    status: OrderStatus | None = Field(
        default=None, description="Only consider orders in this status (e.g. PENDING)"
    )


class DelayedOrderView(ToolOutput):
    order_id: str
    status: OrderStatus
    promised_delivery_date: date
    days_delayed: int


class IdentifyDelayedOrdersOutput(ToolOutput):
    customer_id: str
    threshold_days: int
    status_filter: OrderStatus | None
    as_of: date
    evaluated_count: int
    delayed_count: int
    delayed_orders: list[DelayedOrderView]


# ----------------------------------------------------------------------------- tickets
class CreateSupportTicketInput(ToolInput):
    customer_id: CustomerId
    order_id: OrderId
    subject: str = Field(min_length=5, max_length=200)
    description: str = Field(min_length=10, max_length=2000)
    priority: TicketPriority = TicketPriority.HIGH
    category: TicketCategory = TicketCategory.DELAYED_ORDER


class CreateSupportTicketOutput(ToolOutput):
    ticket_id: str
    customer_id: str
    order_id: str | None
    status: TicketStatus
    created: bool = Field(description="False when an open ticket already existed (no duplicate)")


class GetTicketStatusInput(ToolInput):
    ticket_id: TicketId


class GetTicketStatusOutput(ToolOutput):
    ticket_id: str
    customer_id: str
    order_id: str | None
    category: TicketCategory
    priority: TicketPriority
    status: TicketStatus
    created_at: datetime


# ------------------------------------------------------------------------ notification
class SendNotificationInput(ToolInput):
    customer_id: CustomerId
    channel: NotificationChannel = NotificationChannel.EMAIL
    message: str = Field(min_length=5, max_length=500)


class SendNotificationOutput(ToolOutput):
    notification_id: str
    customer_id: str
    channel: NotificationChannel
    status: str = Field(description="Always SIMULATED: no message leaves the system")
