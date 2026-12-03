"""Unit of work: one session, one transaction, all repositories."""

from __future__ import annotations

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.infrastructure.repositories.agent import (
    ApprovalRepository,
    ExecutionRepository,
    MemoryRepository,
)
from app.infrastructure.repositories.business import (
    SqlAuditLog,
    SqlOrderRepository,
    SqlTicketRepository,
)


class UnitOfWork:
    """`async with uow_factory() as uow:` commits on success, rolls back on error."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession], clock: Clock) -> None:
        self._factory = session_factory
        self._clock = clock

    async def __aenter__(self) -> UnitOfWork:
        self.session = self._factory()
        self.orders = SqlOrderRepository(self.session)
        self.tickets = SqlTicketRepository(self.session, self._clock)
        self.audit = SqlAuditLog(self.session, self._clock)
        self.executions = ExecutionRepository(self.session)
        self.approvals = ApprovalRepository(self.session)
        self.memories = MemoryRepository(self.session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None:
                await self.session.commit()
            else:
                await self.session.rollback()
        finally:
            await self.session.close()


class UnitOfWorkFactory:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], clock: Clock) -> None:
        self.session_factory = session_factory
        self.clock = clock

    def __call__(self) -> UnitOfWork:
        return UnitOfWork(self.session_factory, self.clock)
