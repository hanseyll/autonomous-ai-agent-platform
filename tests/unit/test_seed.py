"""The demo seed keeps the delay scenario true on the day it is run."""

from __future__ import annotations

from sqlalchemy import func, select

from app.core.clock import FixedClock
from app.infrastructure.database.models import OrderRow, SupportTicketRow
from app.infrastructure.database.seed import seed_demo_data
from tests.conftest import make_container, make_settings


async def _days_late(c, oid: str) -> int:  # type: ignore[no-untyped-def]
    async with c.uow_factory() as uow:
        row = await uow.session.get(OrderRow, oid)
        assert row is not None
        return (c.clock.now().date() - row.promised_delivery_date).days


async def test_reseeding_refreshes_order_dates_to_today(tmp_path, clock: FixedClock) -> None:  # type: ignore[no-untyped-def]
    c = await make_container(make_settings(tmp_path), clock)
    try:
        clock.advance(days=2)
        # Two days later, without a re-seed, the dataset has drifted.
        assert await _days_late(c, "ORD-1004") == 7

        async with c.uow_factory() as uow:
            created = await seed_demo_data(uow.session, clock)
        assert created is False

        assert await _days_late(c, "ORD-1004") == 5
        assert await _days_late(c, "ORD-1001") == 12
        assert await _days_late(c, "ORD-1005") == -4
        async with c.uow_factory() as uow:
            delivered = await uow.session.get(OrderRow, "ORD-1007")
            assert delivered is not None and delivered.delivered_at is not None
            assert (clock.now().date() - delivered.delivered_at.date()).days == 15
            orders = await uow.session.scalar(select(func.count()).select_from(OrderRow))
            tickets = await uow.session.scalar(select(func.count()).select_from(SupportTicketRow))
        assert orders == 10
        assert tickets == 1
    finally:
        await c.close()


async def test_reseeding_leaves_tickets_alone(tmp_path, clock: FixedClock) -> None:  # type: ignore[no-untyped-def]
    c = await make_container(make_settings(tmp_path), clock)
    try:
        async with c.uow_factory() as uow:
            seed = await uow.session.get(SupportTicketRow, "TCK-SEED0001")
            assert seed is not None
            seed.status = "RESOLVED"
            seed.open_dedup_key = None
        async with c.uow_factory() as uow:
            await seed_demo_data(uow.session, clock)
        async with c.uow_factory() as uow:
            seed = await uow.session.get(SupportTicketRow, "TCK-SEED0001")
            assert seed is not None and seed.status == "RESOLVED"
    finally:
        await c.close()
