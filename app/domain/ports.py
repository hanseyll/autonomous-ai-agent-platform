"""Ports (interfaces) the domain and the tools depend on. Adapters live in infrastructure."""

from __future__ import annotations

from typing import Any, Protocol

from app.domain.enums import OrderStatus, TicketCategory, TicketPriority
from app.domain.models import Customer, Order, SupportTicket


class OrderReader(Protocol):
    async def get_customer(self, customer_id: str) -> Customer | None: ...

    async def list_orders(
        self, customer_id: str, status: OrderStatus | None = None
    ) -> list[Order]: ...

    async def get_order(self, order_id: str) -> Order | None: ...


class TicketStore(Protocol):
    async def get(self, ticket_id: str) -> SupportTicket | None: ...

    async def find_open(self, dedup_key: str) -> SupportTicket | None: ...

    async def create_if_absent(
        self,
        *,
        customer_id: str,
        order_id: str | None,
        category: TicketCategory,
        priority: TicketPriority,
        subject: str,
        description: str,
        created_by: str,
        source_execution_id: str | None,
        dedup_key: str,
    ) -> tuple[SupportTicket, bool]:
        """Return (ticket, created). Never creates a second open ticket for dedup_key."""
        ...


class AuditLog(Protocol):
    async def append(
        self,
        *,
        actor: str,
        action: str,
        resource_type: str,
        resource_id: str | None,
        outcome: str,
        execution_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None: ...
