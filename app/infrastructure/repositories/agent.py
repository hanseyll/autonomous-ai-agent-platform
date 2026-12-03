"""Repositories for executions, steps, tool executions, approvals and memories.

State transitions that must not race (approve, consume an approval, resume) are single
conditional UPDATE statements whose row count tells the caller whether it won.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ApprovalStatus, ExecutionStatus
from app.infrastructure.database.models import (
    AgentExecutionRow,
    AgentExecutionStepRow,
    AgentMemoryRow,
    ApprovalRequestRow,
    ToolExecutionRow,
)


class ExecutionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, row: AgentExecutionRow) -> AgentExecutionRow:
        self._s.add(row)
        await self._s.flush()
        return row

    async def get(self, execution_id: str) -> AgentExecutionRow | None:
        return await self._s.get(AgentExecutionRow, execution_id)

    async def find_by_request_key(self, subject: str, key: str) -> AgentExecutionRow | None:
        return await self._s.scalar(
            select(AgentExecutionRow).where(
                AgentExecutionRow.principal_subject == subject,
                AgentExecutionRow.request_idempotency_key == key,
            )
        )

    async def page(
        self, *, offset: int, limit: int, status: ExecutionStatus | None = None
    ) -> tuple[Sequence[AgentExecutionRow], int]:
        base = select(AgentExecutionRow)
        count = select(func.count()).select_from(AgentExecutionRow)
        if status is not None:
            base = base.where(AgentExecutionRow.status == status.value)
            count = count.where(AgentExecutionRow.status == status.value)
        rows = (
            await self._s.scalars(
                base.order_by(AgentExecutionRow.created_at.desc(), AgentExecutionRow.id)
                .offset(offset)
                .limit(limit)
            )
        ).all()
        total = int(await self._s.scalar(count) or 0)
        return rows, total

    async def transition(
        self,
        execution_id: str,
        *,
        from_statuses: set[ExecutionStatus],
        to: ExecutionStatus,
        now: datetime,
    ) -> bool:
        result = await self._s.execute(
            update(AgentExecutionRow)
            .where(
                AgentExecutionRow.id == execution_id,
                AgentExecutionRow.status.in_([s.value for s in from_statuses]),
            )
            .values(status=to.value, updated_at=now)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def request_cancel(self, execution_id: str, now: datetime) -> None:
        await self._s.execute(
            update(AgentExecutionRow)
            .where(AgentExecutionRow.id == execution_id)
            .values(cancel_requested=True, updated_at=now)
        )

    async def is_cancel_requested(self, execution_id: str) -> bool:
        return bool(
            await self._s.scalar(
                select(AgentExecutionRow.cancel_requested).where(
                    AgentExecutionRow.id == execution_id
                )
            )
        )

    # ---------------------------------------------------------------------- steps
    async def add_step(
        self,
        *,
        execution_id: str,
        node: str,
        status: str,
        summary: str,
        detail: dict[str, Any],
        started_at: datetime,
        duration_ms: float,
    ) -> AgentExecutionStepRow:
        current = await self._s.scalar(
            select(func.max(AgentExecutionStepRow.sequence)).where(
                AgentExecutionStepRow.execution_id == execution_id
            )
        )
        row = AgentExecutionStepRow(
            execution_id=execution_id,
            sequence=int(current or 0) + 1,
            node=node,
            status=status,
            summary=summary[:500],
            detail=detail,
            started_at=started_at,
            duration_ms=duration_ms,
        )
        self._s.add(row)
        await self._s.flush()
        return row

    async def steps_page(
        self, execution_id: str, *, offset: int, limit: int
    ) -> tuple[Sequence[AgentExecutionStepRow], int]:
        rows = (
            await self._s.scalars(
                select(AgentExecutionStepRow)
                .where(AgentExecutionStepRow.execution_id == execution_id)
                .order_by(AgentExecutionStepRow.sequence)
                .offset(offset)
                .limit(limit)
            )
        ).all()
        total = int(
            await self._s.scalar(
                select(func.count())
                .select_from(AgentExecutionStepRow)
                .where(AgentExecutionStepRow.execution_id == execution_id)
            )
            or 0
        )
        return rows, total

    # ------------------------------------------------------------- tool executions
    async def add_tool_execution(self, row: ToolExecutionRow) -> ToolExecutionRow:
        self._s.add(row)
        await self._s.flush()
        return row

    async def tool_execution_by_key(self, idempotency_key: str) -> ToolExecutionRow | None:
        return await self._s.scalar(
            select(ToolExecutionRow).where(ToolExecutionRow.idempotency_key == idempotency_key)
        )

    async def tool_executions(self, execution_id: str) -> Sequence[ToolExecutionRow]:
        return (
            await self._s.scalars(
                select(ToolExecutionRow)
                .where(ToolExecutionRow.execution_id == execution_id)
                .order_by(ToolExecutionRow.started_at, ToolExecutionRow.id)
            )
        ).all()


class ApprovalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, row: ApprovalRequestRow) -> ApprovalRequestRow:
        self._s.add(row)
        await self._s.flush()
        return row

    async def get(self, approval_id: str) -> ApprovalRequestRow | None:
        return await self._s.get(ApprovalRequestRow, approval_id)

    async def for_execution(self, execution_id: str) -> Sequence[ApprovalRequestRow]:
        return (
            await self._s.scalars(
                select(ApprovalRequestRow)
                .where(ApprovalRequestRow.execution_id == execution_id)
                .order_by(ApprovalRequestRow.requested_at, ApprovalRequestRow.id)
            )
        ).all()

    async def pending_for_execution(self, execution_id: str) -> ApprovalRequestRow | None:
        return await self._s.scalar(
            select(ApprovalRequestRow).where(
                ApprovalRequestRow.execution_id == execution_id,
                ApprovalRequestRow.status == ApprovalStatus.PENDING.value,
            )
        )

    async def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        decided_by: str,
        comment: str | None,
        now: datetime,
    ) -> bool:
        """PENDING -> APPROVED/REJECTED exactly once. False if someone else decided first."""
        result = await self._s.execute(
            update(ApprovalRequestRow)
            .where(
                ApprovalRequestRow.id == approval_id,
                ApprovalRequestRow.status == ApprovalStatus.PENDING.value,
                ApprovalRequestRow.expires_at > now,
            )
            .values(
                status=(ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED).value,
                decided_by=decided_by,
                decided_at=now,
                decision_comment=comment,
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def consume(self, approval_id: str, *, fingerprint: str, now: datetime) -> bool:
        """APPROVED -> CONSUMED exactly once, only for the exact approved action."""
        result = await self._s.execute(
            update(ApprovalRequestRow)
            .where(
                ApprovalRequestRow.id == approval_id,
                ApprovalRequestRow.status == ApprovalStatus.APPROVED.value,
                ApprovalRequestRow.action_fingerprint == fingerprint,
            )
            .values(status=ApprovalStatus.CONSUMED.value, consumed_at=now)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def expire_pending(self, execution_id: str, now: datetime) -> int:
        result = await self._s.execute(
            update(ApprovalRequestRow)
            .where(
                ApprovalRequestRow.execution_id == execution_id,
                ApprovalRequestRow.status == ApprovalStatus.PENDING.value,
            )
            .values(status=ApprovalStatus.EXPIRED.value, decided_at=now)
        )
        return int(result.rowcount)  # type: ignore[attr-defined]


class MemoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def upsert(
        self,
        *,
        scope: str,
        key: str,
        kind: str,
        value: dict[str, Any],
        source_execution_id: str | None,
        now: datetime,
        expires_at: datetime,
    ) -> AgentMemoryRow:
        row = await self._s.scalar(
            select(AgentMemoryRow).where(AgentMemoryRow.scope == scope, AgentMemoryRow.key == key)
        )
        if row is None:
            row = AgentMemoryRow(
                scope=scope,
                key=key,
                kind=kind,
                value=value,
                source_execution_id=source_execution_id,
                created_at=now,
                updated_at=now,
                expires_at=expires_at,
            )
            self._s.add(row)
        else:
            row.kind = kind
            row.value = value
            row.source_execution_id = source_execution_id
            row.updated_at = now
            row.expires_at = expires_at
        await self._s.flush()
        return row

    async def list_active(self, scope: str, now: datetime) -> Sequence[AgentMemoryRow]:
        return (
            await self._s.scalars(
                select(AgentMemoryRow)
                .where(AgentMemoryRow.scope == scope, AgentMemoryRow.expires_at > now)
                .order_by(AgentMemoryRow.updated_at.desc())
            )
        ).all()

    async def delete_scope(self, scope: str) -> int:
        result = await self._s.execute(delete(AgentMemoryRow).where(AgentMemoryRow.scope == scope))
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def purge_expired(self, now: datetime) -> int:
        result = await self._s.execute(
            delete(AgentMemoryRow).where(AgentMemoryRow.expires_at <= now)
        )
        return int(result.rowcount)  # type: ignore[attr-defined]
