"""Repositories for customers, orders, tickets and the audit log."""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock
from app.core.logging import redact
from app.domain.enums import OrderStatus, TicketCategory, TicketPriority, TicketStatus
from app.domain.models import Customer, Order, SupportTicket
from app.infrastructure.database.models import (
    AuditEventRow,
    CustomerRow,
    OrderRow,
    SupportTicketRow,
)


class SqlOrderRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get_customer(self, customer_id: str) -> Customer | None:
        row = await self._s.get(CustomerRow, customer_id)
        return Customer.model_validate(row) if row else None

    async def list_orders(self, customer_id: str, status: OrderStatus | None = None) -> list[Order]:
        stmt = select(OrderRow).where(OrderRow.customer_id == customer_id)
        if status is not None:
            stmt = stmt.where(OrderRow.status == status.value)
        rows = (await self._s.scalars(stmt.order_by(OrderRow.id))).all()
        return [Order.model_validate(r) for r in rows]

    async def get_order(self, order_id: str) -> Order | None:
        row = await self._s.get(OrderRow, order_id)
        return Order.model_validate(row) if row else None


class SqlTicketRepository:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._s = session
        self._clock = clock

    async def get(self, ticket_id: str) -> SupportTicket | None:
        row = await self._s.get(SupportTicketRow, ticket_id)
        return SupportTicket.model_validate(row) if row else None

    async def find_open(self, dedup_key: str) -> SupportTicket | None:
        row = await self._s.scalar(
            select(SupportTicketRow).where(SupportTicketRow.open_dedup_key == dedup_key)
        )
        return SupportTicket.model_validate(row) if row else None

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
        existing = await self.find_open(dedup_key)
        if existing:
            return existing, False
        now = self._clock.now()
        row = SupportTicketRow(
            id=f"TCK-{secrets.token_hex(4).upper()}",
            customer_id=customer_id,
            order_id=order_id,
            category=category.value,
            priority=priority.value,
            status=TicketStatus.OPEN.value,
            subject=subject,
            description=description,
            created_by=created_by,
            source_execution_id=source_execution_id,
            open_dedup_key=dedup_key,
            created_at=now,
            updated_at=now,
        )
        try:
            async with self._s.begin_nested():
                self._s.add(row)
                await self._s.flush()
        except IntegrityError:
            # A concurrent writer won the race on the unique dedup key: return its ticket.
            winner = await self.find_open(dedup_key)
            if winner is None:
                raise
            return winner, False
        return SupportTicket.model_validate(row), True

    async def close(self, ticket_id: str) -> None:
        row = await self._s.get(SupportTicketRow, ticket_id)
        if row is not None:
            row.status = TicketStatus.CLOSED.value
            row.open_dedup_key = None
            row.updated_at = self._clock.now()

    async def count(self) -> int:
        return len((await self._s.scalars(select(SupportTicketRow.id))).all())


class SqlAuditLog:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._s = session
        self._clock = clock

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
    ) -> None:
        self._s.add(
            AuditEventRow(
                occurred_at=self._clock.now(),
                actor=actor,
                action=action,
                execution_id=execution_id,
                resource_type=resource_type,
                resource_id=resource_id,
                outcome=outcome,
                details=redact(details or {}),
            )
        )
        await self._s.flush()

    async def list_for_execution(self, execution_id: str) -> list[AuditEventRow]:
        stmt = (
            select(AuditEventRow)
            .where(AuditEventRow.execution_id == execution_id)
            .order_by(AuditEventRow.occurred_at, AuditEventRow.id)
        )
        return list((await self._s.scalars(stmt)).all())
