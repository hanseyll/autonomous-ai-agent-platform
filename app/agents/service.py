"""Application service: the use cases behind the API.

create -> run (graph) -> [AWAITING_APPROVAL] -> approve|reject -> resume -> ... -> terminal
cancel works in any non-terminal state.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.agents.orchestrator import Orchestrator
from app.agents.prompts import PROMPT_VERSION
from app.agents.state import AgentState, initial_state
from app.approvals.service import ApprovalService
from app.core.clock import Clock
from app.core.config import Settings
from app.core.logging import get_logger, redact_text
from app.core.security import Permission, Principal
from app.domain.enums import ExecutionStatus
from app.domain.errors import Conflict, NotFound, RateLimited, ValidationFailed
from app.infrastructure.database.models import AgentExecutionRow, new_id
from app.infrastructure.redis.coordination import Coordinator
from app.infrastructure.repositories.uow import UnitOfWorkFactory
from app.observability import metrics

log = get_logger(__name__)


class AgentService:
    def __init__(
        self,
        *,
        settings: Settings,
        orchestrator: Orchestrator,
        approvals: ApprovalService,
        uow_factory: UnitOfWorkFactory,
        coordinator: Coordinator,
        clock: Clock,
        provider_name: str,
        model: str,
    ) -> None:
        self._s = settings
        self._orch = orchestrator
        self._approvals = approvals
        self._uow = uow_factory
        self._coord = coordinator
        self._clock = clock
        self._provider = provider_name
        self._model = model
        self._tasks: dict[str, asyncio.Task[None]] = {}

    # ------------------------------------------------------------------ use cases
    async def create(
        self, *, instruction: str, principal: Principal, request_key: str | None = None
    ) -> str:
        principal.require(Permission.EXECUTIONS_CREATE)
        if await self._coord.hit_rate_limit(
            f"create:{principal.subject}", limit=self._s.rate_limit_per_minute, window_s=60
        ):
            raise RateLimited("too many executions created; retry in a minute")
        text = instruction.strip()
        if not text:
            raise ValidationFailed("instruction must not be empty")
        if len(text) > self._s.agent_max_instruction_chars:
            raise ValidationFailed(
                f"instruction exceeds {self._s.agent_max_instruction_chars} characters"
            )
        async with self._uow() as uow:
            if request_key:
                existing = await uow.executions.find_by_request_key(principal.subject, request_key)
                if existing is not None:
                    return existing.id
            execution_id = new_id()
            now = self._clock.now()
            state = initial_state(
                execution_id=execution_id,
                instruction=text,
                principal=principal.to_dict(),
                now=now,
                timeout_s=self._s.agent_execution_timeout_s,
                prompt_version=PROMPT_VERSION,
            )
            await uow.executions.add(
                AgentExecutionRow(
                    id=execution_id,
                    instruction=redact_text(text),
                    status=ExecutionStatus.PENDING.value,
                    principal_subject=principal.subject,
                    principal=principal.to_dict(),
                    request_idempotency_key=request_key,
                    llm_provider=self._provider,
                    model=self._model,
                    state=dict(state),
                    created_at=now,
                    updated_at=now,
                )
            )
            await uow.audit.append(
                actor=principal.subject,
                action="execution.created",
                resource_type="agent_execution",
                resource_id=execution_id,
                outcome="success",
                execution_id=execution_id,
                details={"instruction_chars": len(text)},
            )
        await self._dispatch(execution_id)
        return execution_id

    async def approve(
        self,
        execution_id: str,
        *,
        principal: Principal,
        approval_id: str | None,
        comment: str | None,
    ) -> None:
        await self._decide(execution_id, principal, True, approval_id, comment)

    async def reject(
        self,
        execution_id: str,
        *,
        principal: Principal,
        approval_id: str | None,
        comment: str | None,
    ) -> None:
        await self._decide(execution_id, principal, False, approval_id, comment)

    async def _decide(
        self,
        execution_id: str,
        principal: Principal,
        approve: bool,
        approval_id: str | None,
        comment: str | None,
    ) -> None:
        async with self._coord.lock(f"decide:{execution_id}", ttl_s=30), self._uow() as uow:
            await self._approvals.decide(
                uow,
                execution_id=execution_id,
                principal=principal,
                approve=approve,
                approval_id=approval_id,
                comment=comment,
            )
        await self._dispatch(execution_id)

    async def cancel(self, execution_id: str, *, principal: Principal) -> None:
        principal.require(Permission.EXECUTIONS_CANCEL)
        resume_now = False
        async with self._uow() as uow:
            row = await uow.executions.get(execution_id)
            if row is None:
                raise NotFound(f"execution '{execution_id}' not found")
            if ExecutionStatus(row.status).is_terminal:
                raise Conflict(f"execution is already {row.status}")
            now = self._clock.now()
            await uow.executions.request_cancel(execution_id, now)
            if row.status == ExecutionStatus.AWAITING_APPROVAL.value:
                # Nothing is running: finish it now through the graph (expires the approval).
                if not await uow.executions.transition(
                    execution_id,
                    from_statuses={ExecutionStatus.AWAITING_APPROVAL},
                    to=ExecutionStatus.RUNNING,
                    now=now,
                ):
                    raise Conflict("execution changed state concurrently")
                state = dict(row.state)
                state["resume"] = {"decision": "cancelled"}
                state["status"] = ExecutionStatus.RUNNING.value
                row.state = state
                resume_now = True
            await uow.audit.append(
                actor=principal.subject,
                action="execution.cancel_requested",
                resource_type="agent_execution",
                resource_id=execution_id,
                outcome="accepted",
                execution_id=execution_id,
            )
        if resume_now:
            await self._dispatch(execution_id)

    # ------------------------------------------------------------------- running
    async def _dispatch(self, execution_id: str) -> None:
        if self._s.execution_mode == "inline":
            await self.run(execution_id)
            return
        task = asyncio.create_task(self.run(execution_id), name=f"execution-{execution_id}")
        self._tasks[execution_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(execution_id, None))

    async def run(self, execution_id: str) -> None:
        """Run (or resume) the graph until it stops or interrupts. Never raises."""
        t0 = time.perf_counter()
        try:
            async with self._coord.lock(f"execution:{execution_id}", ttl_s=900):
                async with self._uow() as uow:
                    row = await uow.executions.get(execution_id)
                    if row is None:
                        raise NotFound(execution_id)
                    state: AgentState = dict(row.state)  # type: ignore[assignment]
                    if ExecutionStatus(row.status).is_terminal:
                        return
                recursion = (
                    self._s.agent_max_iterations * 12 + self._s.agent_max_tool_calls * 6 + 50
                )
                final = await self._orch.run(state, recursion_limit=recursion)
            status = final.get("status", "")
            if ExecutionStatus(status).is_terminal:
                response = final.get("final_response") or {}
                metrics.EXECUTIONS.labels(status=status, outcome=response.get("outcome", "")).inc()
                metrics.EXECUTION_COST.observe(final["counters"]["cost_usd"])
        except Conflict:
            log.warning("execution.already_running", execution_id=execution_id)
        except Exception as exc:
            log.exception(
                "execution.crashed", execution_id=execution_id, error_type=type(exc).__name__
            )
            await self._mark_failed(execution_id, type(exc).__name__)
        finally:
            metrics.EXECUTION_DURATION.observe(time.perf_counter() - t0)

    async def _mark_failed(self, execution_id: str, error_type: str) -> None:
        try:
            async with self._uow() as uow:
                row = await uow.executions.get(execution_id)
                if row is None or ExecutionStatus(row.status).is_terminal:
                    return
                now = self._clock.now()
                row.status = ExecutionStatus.FAILED.value
                row.stop_reason = "internal_error"
                row.error = {"category": "INTERNAL", "message": f"engine error ({error_type})"}
                row.finished_at = now
                row.updated_at = now
                state = dict(row.state)
                state.update(status=row.status, stop_reason=row.stop_reason, error=row.error)
                row.state = state
                metrics.EXECUTIONS.labels(status="FAILED", outcome="failed").inc()
        except Exception:  # pragma: no cover - best effort
            log.exception("execution.mark_failed_error", execution_id=execution_id)

    async def recover_interrupted(self) -> int:
        """At startup: runs left RUNNING/PENDING by a dead process are marked FAILED.
        (Re-running them automatically could repeat work the old process did.)"""
        count = 0
        async with self._uow() as uow:
            rows, _ = await uow.executions.page(
                offset=0, limit=1000, status=ExecutionStatus.RUNNING
            )
            pending, _ = await uow.executions.page(
                offset=0, limit=1000, status=ExecutionStatus.PENDING
            )
            for row in [*rows, *pending]:
                if row.id in self._tasks:
                    continue
                row.status = ExecutionStatus.FAILED.value
                row.stop_reason = "process_restarted"
                row.finished_at = self._clock.now()
                count += 1
        return count

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def wait_idle(self, timeout_s: float = 10.0) -> None:
        """Wait for background runs (tests and graceful shutdown)."""
        deadline = time.monotonic() + timeout_s
        while self._tasks and time.monotonic() < deadline:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    def running(self) -> list[str]:
        return list(self._tasks)

    @staticmethod
    def describe_graph(orchestrator: Orchestrator) -> dict[str, Any]:
        return {"mermaid": orchestrator.mermaid()}
