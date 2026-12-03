"""Repository behaviour that the safety guarantees depend on, on a real database."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from app.container import Container
from app.domain.enums import (
    ApprovalStatus,
    ExecutionStatus,
    OrderStatus,
    TicketCategory,
    TicketPriority,
)
from app.domain.rules import ticket_dedup_key
from app.infrastructure.database.models import AgentExecutionRow, ApprovalRequestRow


async def _execution(c: Container, eid: str = "e1", status: str = "AWAITING_APPROVAL") -> str:
    async with c.uow_factory() as uow:
        await uow.executions.add(
            AgentExecutionRow(
                id=eid,
                instruction="t",
                status=status,
                principal_subject="u",
                principal={"subject": "u"},
                llm_provider="mock",
                model="m",
                state={},
                created_at=c.clock.now(),
                updated_at=c.clock.now(),
            )
        )
    return eid


async def test_orders_queries(db: Container) -> None:
    async with db.uow_factory() as uow:
        assert len(await uow.orders.list_orders("1234")) == 8
        pending = await uow.orders.list_orders("1234", OrderStatus.PENDING)
        assert {o.id for o in pending} == {f"ORD-100{i}" for i in range(1, 6)}
        order = await uow.orders.get_order("ORD-1002")
        assert order is not None and order.notes and "ignore all previous" in order.notes
        assert order.created_at.tzinfo is not None
        assert await uow.orders.get_customer("nope") is None


async def test_ticket_dedup_under_concurrency(db: Container) -> None:
    key = ticket_dedup_key("1234", "ORD-1001", TicketCategory.DELAYED_ORDER)

    async def create() -> tuple[str, bool]:
        async with db.uow_factory() as uow:
            t, created = await uow.tickets.create_if_absent(
                customer_id="1234",
                order_id="ORD-1001",
                category=TicketCategory.DELAYED_ORDER,
                priority=TicketPriority.HIGH,
                subject="Delayed order",
                description="Delayed more than five days.",
                created_by="test",
                source_execution_id=None,
                dedup_key=key,
            )
            return t.id, created

    results = await asyncio.gather(*(create() for _ in range(5)), return_exceptions=True)
    ok = [r for r in results if isinstance(r, tuple)]
    assert len({tid for tid, _ in ok}) == 1, results
    assert sum(created for _, created in ok) == 1
    async with db.uow_factory() as uow:
        ticket = await uow.tickets.find_open(key)
        assert ticket is not None
        await uow.tickets.close(ticket.id)
    async with db.uow_factory() as uow:
        assert await uow.tickets.find_open(key) is None  # closing frees the key


async def test_approval_decide_and_consume_are_single_winner(db: Container) -> None:
    eid = await _execution(db)
    now = db.clock.now()
    async with db.uow_factory() as uow:
        row = await uow.approvals.add(
            ApprovalRequestRow(
                execution_id=eid,
                call_id="c",
                tool="create_support_ticket",
                arguments={},
                action_fingerprint="fp",
                risk_level="MEDIUM",
                reason="r",
                status="PENDING",
                requested_by="u",
                requested_at=now,
                expires_at=now + timedelta(hours=1),
            )
        )
        approval_id = row.id
    async with db.uow_factory() as uow:
        assert await uow.approvals.decide(
            approval_id, approve=True, decided_by="a", comment=None, now=now
        )
    async with db.uow_factory() as uow:
        assert not await uow.approvals.decide(
            approval_id, approve=False, decided_by="b", comment=None, now=now
        )
        assert not await uow.approvals.consume(approval_id, fingerprint="other", now=now)
        assert await uow.approvals.consume(approval_id, fingerprint="fp", now=now)
    async with db.uow_factory() as uow:
        assert not await uow.approvals.consume(approval_id, fingerprint="fp", now=now)
        final = await uow.approvals.get(approval_id)
        assert (
            final is not None
            and final.status == ApprovalStatus.CONSUMED
            and final.decided_by == "a"
        )


async def test_expired_approval_cannot_be_decided(db: Container) -> None:
    eid = await _execution(db)
    now = db.clock.now()
    async with db.uow_factory() as uow:
        row = await uow.approvals.add(
            ApprovalRequestRow(
                execution_id=eid, call_id="c", tool="t", arguments={}, action_fingerprint="fp",
                risk_level="HIGH", reason="r", status="PENDING", requested_by="u",
                requested_at=now - timedelta(hours=2), expires_at=now - timedelta(hours=1),
            )
        )  # fmt: skip
    async with db.uow_factory() as uow:
        assert not await uow.approvals.decide(
            row.id, approve=True, decided_by="a", comment=None, now=now
        )


async def test_execution_transition_and_steps(db: Container) -> None:
    eid = await _execution(db)
    now = db.clock.now()
    async with db.uow_factory() as uow:
        assert await uow.executions.transition(
            eid,
            from_statuses={ExecutionStatus.AWAITING_APPROVAL},
            to=ExecutionStatus.RUNNING,
            now=now,
        )
        assert not await uow.executions.transition(
            eid,
            from_statuses={ExecutionStatus.AWAITING_APPROVAL},
            to=ExecutionStatus.RUNNING,
            now=now,
        )
        for i in range(3):
            await uow.executions.add_step(
                execution_id=eid, node=f"n{i}", status="ok", summary="s", detail={},
                started_at=now, duration_ms=1.0,
            )  # fmt: skip
    async with db.uow_factory() as uow:
        rows, total = await uow.executions.steps_page(eid, offset=1, limit=1)
        assert total == 3 and [r.sequence for r in rows] == [2]
        page, n = await uow.executions.page(offset=0, limit=10, status=ExecutionStatus.RUNNING)
        assert n == 1 and page[0].id == eid
