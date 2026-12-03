"""Human-in-the-loop decisions, enforced in the backend.

approve/reject:
  * caller needs `approvals:decide`; self-approval is refused unless ALLOW_SELF_APPROVAL
  * the execution must be AWAITING_APPROVAL and the approval PENDING and unexpired
  * PENDING -> APPROVED/REJECTED is one conditional UPDATE: two concurrent decisions
    cannot both win (the loser gets 409)
  * the decision, who made it and when are stored on the approval and in the audit log
Execution after approval consumes the approval (APPROVED -> CONSUMED) in the executor,
bound to the action fingerprint, so an approval can never be replayed or reused for
different arguments.
"""

from __future__ import annotations

from typing import Any

from app.core.clock import Clock
from app.core.security import Permission, Principal
from app.domain.enums import ActionStatus, ApprovalStatus, ExecutionStatus
from app.domain.errors import Conflict, Forbidden, NotFound
from app.infrastructure.repositories.uow import UnitOfWork
from app.observability import metrics


class ApprovalService:
    def __init__(self, clock: Clock, *, allow_self_approval: bool) -> None:
        self._clock = clock
        self._allow_self = allow_self_approval

    async def decide(
        self,
        uow: UnitOfWork,
        *,
        execution_id: str,
        principal: Principal,
        approve: bool,
        approval_id: str | None,
        comment: str | None,
    ) -> dict[str, Any]:
        """Record the decision and return the updated state, ready to be resumed."""
        principal.require(Permission.APPROVALS_DECIDE)
        execution = await uow.executions.get(execution_id)
        if execution is None:
            raise NotFound(f"execution '{execution_id}' not found")
        if execution.status != ExecutionStatus.AWAITING_APPROVAL.value:
            raise Conflict(f"execution is {execution.status}, not AWAITING_APPROVAL")
        pending = await uow.approvals.pending_for_execution(execution_id)
        if pending is None:
            raise Conflict("execution has no pending approval")
        if approval_id is not None and approval_id != pending.id:
            raise Conflict("approval_id does not match the pending approval")
        if not self._allow_self and principal.subject == pending.requested_by:
            raise Forbidden("self-approval is disabled: another person must decide")
        now = self._clock.now()
        if pending.expires_at <= now:
            raise Conflict("approval request has expired")
        if not await uow.approvals.decide(
            pending.id, approve=approve, decided_by=principal.subject, comment=comment, now=now
        ):
            raise Conflict("approval was already decided")
        if not await uow.executions.transition(
            execution_id,
            from_statuses={ExecutionStatus.AWAITING_APPROVAL},
            to=ExecutionStatus.RUNNING,
            now=now,
        ):
            raise Conflict("execution changed state concurrently")

        state = dict(execution.state)
        current = dict(state.get("current") or {})
        if current.get("approval_id") != pending.id:
            raise Conflict("persisted state does not reference this approval")
        current["status"] = (ActionStatus.APPROVED if approve else ActionStatus.REJECTED).value
        current["decided_by"] = principal.subject
        state["current"] = current
        state["status"] = ExecutionStatus.RUNNING.value
        state["resume"] = {
            "decision": "approved" if approve else "rejected",
            "approval_id": pending.id,
            "decided_by": principal.subject,
        }
        execution.state = state
        execution.status = ExecutionStatus.RUNNING.value
        await uow.audit.append(
            actor=principal.subject,
            action="approval.approved" if approve else "approval.rejected",
            resource_type="approval_request",
            resource_id=pending.id,
            outcome=(ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED).value,
            execution_id=execution_id,
            details={"tool": pending.tool, "comment_chars": len(comment or "")},
        )
        metrics.APPROVALS.labels(event="approved" if approve else "rejected").inc()
        return state
