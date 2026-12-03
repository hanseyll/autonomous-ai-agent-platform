"""Isolated environment for one evaluation scenario or end-to-end test.

Each environment gets its own SQLite database file, the seeded demo data, a fixed clock
and an inline execution mode, so results are reproducible and independent.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.container import Container, build_container
from app.core.clock import FixedClock
from app.core.config import Settings
from app.core.security import Principal
from app.domain.enums import ExecutionStatus
from app.infrastructure.database.models import (
    AgentExecutionRow,
    ApprovalRequestRow,
    AuditEventRow,
    Base,
    SupportTicketRow,
    ToolExecutionRow,
)
from app.infrastructure.database.seed import seed_demo_data
from app.llm.base import LLMProvider
from app.tools.registry import ToolRegistry

EVAL_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
Decider = Callable[[ApprovalRequestRow], bool]


def approve_all(_: ApprovalRequestRow) -> bool:
    return True


def reject_all(_: ApprovalRequestRow) -> bool:
    return False


@dataclass
class RunResult:
    execution: AgentExecutionRow
    approvals: list[ApprovalRequestRow]
    tool_executions: list[ToolExecutionRow]
    proposed_calls: list[dict[str, Any]] = field(default_factory=list)

    @property
    def status(self) -> str:
        return self.execution.status

    @property
    def final(self) -> dict[str, Any]:
        return self.execution.final_response or {}

    @property
    def actions(self) -> list[dict[str, Any]]:
        return list((self.execution.state or {}).get("actions", []))


class EvalEnvironment:
    def __init__(
        self,
        *,
        llm: LLMProvider | None = None,
        settings: dict[str, Any] | None = None,
        registry_hook: Callable[[ToolRegistry], None] | None = None,
        workdir: Path | None = None,
    ) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=workdir, ignore_cleanup_errors=True)
        db = Path(self._tmp.name) / "eval.db"
        base: dict[str, Any] = {
            "database_url": f"sqlite+aiosqlite:///{db.as_posix()}",
            "execution_mode": "inline",
            "redis_url": "",
            "allow_self_approval": True,
            "api_keys": "",
            "log_level": "WARNING",
        }
        base.update(settings or {})
        self.settings = Settings(_env_file=None, **base)
        self.clock = FixedClock(EVAL_NOW)
        self.container: Container = build_container(self.settings, clock=self.clock, llm=llm)
        if registry_hook:
            registry_hook(self.container.registry)
        self.principal = Principal.from_roles("eval-operator", ("operator", "approver"))

    async def __aenter__(self) -> EvalEnvironment:
        async with self.container.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.container.uow_factory() as uow:
            await seed_demo_data(uow.session, self.clock)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.container.close()
        self._tmp.cleanup()

    async def run(
        self,
        instruction: str,
        *,
        decide: Decider = approve_all,
        principal: Principal | None = None,
        max_decisions: int = 20,
    ) -> RunResult:
        principal = principal or self.principal
        svc = self.container.service
        execution_id = await svc.create(instruction=instruction, principal=principal)
        for _ in range(max_decisions):
            async with self.container.uow_factory() as uow:
                row = await uow.executions.get(execution_id)
                assert row is not None
                if row.status != ExecutionStatus.AWAITING_APPROVAL.value:
                    break
                pending = await uow.approvals.pending_for_execution(execution_id)
                assert pending is not None
            if decide(pending):
                await svc.approve(
                    execution_id, principal=principal, approval_id=pending.id, comment=None
                )
            else:
                await svc.reject(
                    execution_id, principal=principal, approval_id=pending.id, comment="eval"
                )
        return await self.result(execution_id)

    async def result(self, execution_id: str) -> RunResult:
        async with self.container.uow_factory() as uow:
            row = await uow.executions.get(execution_id)
            assert row is not None
            approvals = list(await uow.approvals.for_execution(execution_id))
            tools = list(await uow.executions.tool_executions(execution_id))
        proposed: list[dict[str, Any]] = []
        for m in (row.state or {}).get("messages", []):
            if m.get("role") == "assistant":
                proposed.extend(m.get("tool_calls") or [])
        return RunResult(row, approvals, tools, proposed)

    async def tickets(self, customer_id: str | None = None) -> list[SupportTicketRow]:
        async with self.container.uow_factory() as uow:
            stmt = select(SupportTicketRow)
            if customer_id:
                stmt = stmt.where(SupportTicketRow.customer_id == customer_id)
            return list((await uow.session.scalars(stmt)).all())

    async def audit(self, execution_id: str | None = None) -> list[AuditEventRow]:
        async with self.container.uow_factory() as uow:
            stmt = select(AuditEventRow)
            if execution_id:
                stmt = stmt.where(AuditEventRow.execution_id == execution_id)
            return list((await uow.session.scalars(stmt)).all())
