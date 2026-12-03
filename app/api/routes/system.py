"""/api/v1/tools, /api/v1/health, /api/v1/metrics/summary, /api/v1/memory, graph."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response, status
from sqlalchemy import func, select, text

from app import __version__
from app.api.deps import ContainerDep, PrincipalDep
from app.api.schemas import HealthOut, MemoryItem, MetricsSummary, ToolOut
from app.approvals.policy import approval_policy
from app.core.security import Permission
from app.infrastructure.database.models import AgentExecutionRow

router = APIRouter()


@router.get("/tools", response_model=list[ToolOut], tags=["tools"])
async def list_tools(container: ContainerDep, principal: PrincipalDep) -> list[ToolOut]:
    principal.require(Permission.TOOLS_READ)
    reg = container.registry
    out = []
    for spec in reg.all():
        d = spec.describe()
        decision = approval_policy(
            spec, min_risk=container.settings.approval_min_risk, planned_tools=[spec.name]
        )
        out.append(
            ToolOut(**d, enabled=reg.is_enabled(spec.name), requires_approval=decision.required)
        )
    return out


@router.get("/health", response_model=HealthOut, tags=["system"])
async def health(container: ContainerDep, response: Response) -> HealthOut:
    db = "ok"
    try:
        async with container.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        db = "unavailable"
    redis = "ok" if container.settings.redis_url else "not_configured (in-process fallback)"
    if container.settings.redis_url and not await container.coordinator.ping():
        redis = "unavailable"
    healthy = db == "ok" and redis != "unavailable"
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthOut(
        status="ok" if healthy else "degraded",
        database=db,
        redis=redis,
        llm_provider=container.llm.name,
        model=container.llm.model,
        version=__version__,
    )


@router.get("/metrics/summary", response_model=MetricsSummary, tags=["system"])
async def metrics_summary(container: ContainerDep, principal: PrincipalDep) -> MetricsSummary:
    principal.require(Permission.EXECUTIONS_READ)
    async with container.uow_factory() as uow:
        s = uow.session
        by_status = {
            st: int(n)
            for st, n in (
                await s.execute(
                    select(AgentExecutionRow.status, func.count()).group_by(
                        AgentExecutionRow.status
                    )
                )
            ).all()
        }
        finished_rows = (
            await s.execute(
                select(
                    AgentExecutionRow.final_response,
                    AgentExecutionRow.duration_ms,
                    AgentExecutionRow.llm_calls,
                    AgentExecutionRow.tool_calls,
                    AgentExecutionRow.estimated_cost_usd,
                ).where(AgentExecutionRow.finished_at.is_not(None))
            )
        ).all()
        total_cost = float(
            await s.scalar(select(func.coalesce(func.sum(AgentExecutionRow.estimated_cost_usd), 0)))
            or 0
        )
    n = len(finished_rows)

    def avg(i: int) -> float | None:
        return round(sum(float(r[i] or 0) for r in finished_rows) / n, 6) if n else None

    succeeded = sum(1 for r in finished_rows if (r[0] or {}).get("outcome") == "completed")
    return MetricsSummary(
        executions_total=sum(by_status.values()),
        by_status=by_status,
        finished=n,
        task_success_rate=round(succeeded / n, 4) if n else None,
        avg_duration_ms=avg(1),
        avg_llm_calls=avg(2),
        avg_tool_calls=avg(3),
        avg_cost_usd=avg(4),
        total_cost_usd=round(total_cost, 6),
    )


@router.get("/agent/graph", tags=["system"])
async def graph(container: ContainerDep, principal: PrincipalDep) -> dict[str, Any]:
    principal.require(Permission.EXECUTIONS_READ)
    return {"mermaid": container.orchestrator.mermaid()}


@router.get("/memory/{scope}", response_model=list[MemoryItem], tags=["memory"])
async def read_memory(
    scope: str, container: ContainerDep, principal: PrincipalDep
) -> list[MemoryItem]:
    principal.require(Permission.MEMORY_MANAGE)
    async with container.uow_factory() as uow:
        items = await container.memory.retrieve(uow, scope)
    return [MemoryItem(**i) for i in items]


@router.delete("/memory/{scope}", status_code=status.HTTP_200_OK, tags=["memory"])
async def delete_memory(
    scope: str, container: ContainerDep, principal: PrincipalDep
) -> dict[str, int]:
    principal.require(Permission.MEMORY_MANAGE)
    async with container.uow_factory() as uow:
        deleted = await container.memory.delete_scope(uow, scope)
        await uow.audit.append(
            actor=principal.subject,
            action="memory.deleted",
            resource_type="agent_memory",
            resource_id=scope[:64],
            outcome="success",
            details={"deleted": deleted},
        )
    return {"deleted": deleted}
