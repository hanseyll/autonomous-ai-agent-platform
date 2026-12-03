"""/api/v1/agent/executions"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Response, status

from app.api.deps import ContainerDep, PrincipalDep
from app.api.schemas import (
    DecisionIn,
    ErrorResponse,
    ExecutionCreate,
    ExecutionListItem,
    ExecutionMetrics,
    ExecutionOut,
    Page,
    StepOut,
)
from app.container import Container
from app.core.security import Permission
from app.domain.agent import ApprovalRequest
from app.domain.enums import ExecutionStatus
from app.domain.errors import NotFound
from app.infrastructure.database.models import AgentExecutionRow, ApprovalRequestRow

router = APIRouter(prefix="/agent/executions", tags=["executions"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    429: {"model": ErrorResponse},
}


def _approval(row: ApprovalRequestRow) -> ApprovalRequest:
    return ApprovalRequest(
        id=row.id,
        execution_id=row.execution_id,
        call_id=row.call_id,
        tool=row.tool,
        arguments=row.arguments,
        risk_level=row.risk_level,
        reason=row.reason,
        status=row.status,
        requested_by=row.requested_by,
        requested_at=row.requested_at,
        expires_at=row.expires_at,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        decision_comment=row.decision_comment,
    )


async def _load(container: Container, execution_id: str) -> ExecutionOut:
    async with container.uow_factory() as uow:
        row = await uow.executions.get(execution_id)
        if row is None:
            raise NotFound(f"execution '{execution_id}' not found")
        approvals = [_approval(a) for a in await uow.approvals.for_execution(execution_id)]
    return _out(row, approvals)


def _out(row: AgentExecutionRow, approvals: list[ApprovalRequest]) -> ExecutionOut:
    state = row.state or {}
    pending = next((a for a in approvals if a.status == "PENDING"), None)
    return ExecutionOut(
        id=row.id,
        status=row.status,
        instruction=row.instruction,
        created_by=row.principal_subject,
        llm_provider=row.llm_provider,
        model=row.model,
        created_at=row.created_at,
        updated_at=row.updated_at,
        finished_at=row.finished_at,
        stop_reason=row.stop_reason,
        error=row.error,
        plan=row.plan,
        actions=list(state.get("actions", [])),
        pending_approval=pending if row.status == ExecutionStatus.AWAITING_APPROVAL else None,
        approvals=approvals,
        final_response=row.final_response,
        warnings=list(state.get("warnings", [])),
        metrics=ExecutionMetrics(
            iterations=row.iterations,
            llm_calls=row.llm_calls,
            tool_calls=row.tool_calls,
            prompt_tokens=row.prompt_tokens,
            completion_tokens=row.completion_tokens,
            estimated_cost_usd=row.estimated_cost_usd,
            llm_latency_ms=round(row.llm_latency_ms, 2),
            tool_latency_ms=round(row.tool_latency_ms, 2),
            duration_ms=round(row.duration_ms, 2),
        ),
    )


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ExecutionOut,
    responses=_ERRORS,
    summary="Start an execution from a natural-language instruction",
)
async def create_execution(
    body: ExecutionCreate,
    response: Response,
    container: ContainerDep,
    principal: PrincipalDep,
    idempotency_key: Annotated[str | None, Header(max_length=100)] = None,
) -> ExecutionOut:
    execution_id = await container.service.create(
        instruction=body.instruction, principal=principal, request_key=idempotency_key
    )
    response.headers["Location"] = f"/api/v1/agent/executions/{execution_id}"
    return await _load(container, execution_id)


@router.get("", response_model=Page[ExecutionListItem], responses=_ERRORS)
async def list_executions(
    container: ContainerDep,
    principal: PrincipalDep,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    status_filter: Annotated[ExecutionStatus | None, Query(alias="status")] = None,
) -> Page[ExecutionListItem]:
    principal.require(Permission.EXECUTIONS_READ)
    async with container.uow_factory() as uow:
        rows, total = await uow.executions.page(
            offset=(page - 1) * page_size, limit=page_size, status=status_filter
        )
    items = [
        ExecutionListItem(
            id=r.id,
            status=r.status,
            instruction=r.instruction[:200],
            created_by=r.principal_subject,
            created_at=r.created_at,
            finished_at=r.finished_at,
            stop_reason=r.stop_reason,
            outcome=(r.final_response or {}).get("outcome"),
        )
        for r in rows
    ]
    return Page[ExecutionListItem](items=items, page=page, page_size=page_size, total=total)


@router.get("/{execution_id}", response_model=ExecutionOut, responses=_ERRORS)
async def get_execution(
    execution_id: str, container: ContainerDep, principal: PrincipalDep
) -> ExecutionOut:
    principal.require(Permission.EXECUTIONS_READ)
    return await _load(container, execution_id)


@router.get("/{execution_id}/steps", response_model=Page[StepOut], responses=_ERRORS)
async def get_steps(
    execution_id: str,
    container: ContainerDep,
    principal: PrincipalDep,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 100,
) -> Page[StepOut]:
    principal.require(Permission.EXECUTIONS_READ)
    async with container.uow_factory() as uow:
        if await uow.executions.get(execution_id) is None:
            raise NotFound(f"execution '{execution_id}' not found")
        rows, total = await uow.executions.steps_page(
            execution_id, offset=(page - 1) * page_size, limit=page_size
        )
    items = [
        StepOut(
            sequence=r.sequence,
            node=r.node,
            status=r.status,
            summary=r.summary,
            detail=r.detail,
            started_at=r.started_at,
            duration_ms=round(r.duration_ms, 2),
        )
        for r in rows
    ]
    return Page[StepOut](items=items, page=page, page_size=page_size, total=total)


@router.post(
    "/{execution_id}/approve",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ExecutionOut,
    responses=_ERRORS,
    summary="Approve the pending action; the execution resumes",
)
async def approve(
    execution_id: str, body: DecisionIn, container: ContainerDep, principal: PrincipalDep
) -> ExecutionOut:
    await container.service.approve(
        execution_id, principal=principal, approval_id=body.approval_id, comment=body.comment
    )
    return await _load(container, execution_id)


@router.post(
    "/{execution_id}/reject",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ExecutionOut,
    responses=_ERRORS,
    summary="Reject the pending action; it is never executed",
)
async def reject(
    execution_id: str, body: DecisionIn, container: ContainerDep, principal: PrincipalDep
) -> ExecutionOut:
    await container.service.reject(
        execution_id, principal=principal, approval_id=body.approval_id, comment=body.comment
    )
    return await _load(container, execution_id)


@router.post(
    "/{execution_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ExecutionOut,
    responses=_ERRORS,
)
async def cancel(
    execution_id: str, container: ContainerDep, principal: PrincipalDep
) -> ExecutionOut:
    await container.service.cancel(execution_id, principal=principal)
    return await _load(container, execution_id)
