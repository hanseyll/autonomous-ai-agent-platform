"""Executor guarantees: validation chain, retry policy, idempotency, approval binding.
Handlers: business invariants. Uses a throwaway SQLite database (no network)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from app.agents.executor import ActionInvalid, ToolExecutor, ValidatedAction
from app.container import Container
from app.core.security import Principal
from app.domain import rules
from app.domain.agent import ToolCallRequest
from app.domain.enums import ActionStatus, ApprovalStatus, ErrorCategory
from app.domain.errors import Conflict, TransientToolError
from app.infrastructure.database.models import ApprovalRequestRow

ADMIN = Principal.from_roles("ada", ("admin",))
OPERATOR = Principal.from_roles("olivia", ("operator",))


def _executor(c: Container, **kw: Any) -> ToolExecutor:
    return ToolExecutor(
        registry=c.registry,
        uow_factory=c.uow_factory,
        clock=c.clock,
        retry_backoff_s=0.0,
        **kw,
    )


def _call(tool: str, args: dict[str, Any], call_id: str = "c1") -> ToolCallRequest:
    return ToolCallRequest(call_id=call_id, tool=tool, arguments=args)


def _validate(
    ex: ToolExecutor, call: ToolCallRequest, p: Principal = ADMIN, **kw: Any
) -> ValidatedAction:
    return ex.validate(
        call,
        principal=p,
        signatures=kw.get("signatures", {}),
        rejected_fingerprints=kw.get("rejected", []),
    )


async def _make_execution(c: Container, execution_id: str = "exec-1") -> str:
    from app.infrastructure.database.models import AgentExecutionRow

    async with c.uow_factory() as uow:
        await uow.executions.add(
            AgentExecutionRow(
                id=execution_id,
                instruction="t",
                status="RUNNING",
                principal_subject="ada",
                principal=ADMIN.to_dict(),
                llm_provider="mock",
                model="m",
                state={},
                created_at=c.clock.now(),
                updated_at=c.clock.now(),
            )
        )
    return execution_id


# -------------------------------------------------------------------- validation
async def test_validation_chain(container: Container) -> None:
    ex = _executor(container)
    cases = [
        (
            ToolCallRequest(
                call_id="x", tool="get_customer_orders", arguments_error="invalid JSON"
            ),
            ErrorCategory.LLM_OUTPUT,
        ),
        (_call("exec_shell", {"cmd": "rm -rf /"}), ErrorCategory.VALIDATION),
        (_call("get_customer_orders", {"customer_id": "1 OR 1=1"}), ErrorCategory.VALIDATION),
    ]
    for call, category in cases:
        with pytest.raises(ActionInvalid) as info:
            _validate(ex, call)
        assert info.value.error.category == category


async def test_permission_denied_for_notifications(container: Container) -> None:
    ex = _executor(container)
    call = _call("send_notification", {"customer_id": "1234", "message": "hello there"})
    with pytest.raises(ActionInvalid) as info:
        _validate(ex, call, OPERATOR)
    assert info.value.error.category == ErrorCategory.AUTHORIZATION
    assert _validate(ex, call, ADMIN).arguments["channel"] == "EMAIL"  # defaults normalized


async def test_rejected_fingerprint_and_loop_detection(container: Container) -> None:
    ex = _executor(container, loop_max_repeats=2)
    call = _call("get_customer_orders", {"customer_id": "1234"})
    action = _validate(ex, call)
    with pytest.raises(ActionInvalid) as rejected:
        _validate(ex, call, rejected=[action.fingerprint])
    assert rejected.value.error.category == ErrorCategory.AUTHORIZATION
    with pytest.raises(ActionInvalid) as loop:
        _validate(ex, call, signatures={action.fingerprint: 2})
    assert loop.value.fatal and loop.value.error.category == ErrorCategory.LOOP_DETECTED


async def test_disabled_tool_is_unavailable(container: Container) -> None:
    container.registry.disable("get_order_details")
    with pytest.raises(ActionInvalid) as info:
        _validate(_executor(container), _call("get_order_details", {"order_id": "ORD-1001"}))
    assert info.value.error.category == ErrorCategory.UNAVAILABLE


async def test_delay_ticket_needs_evidence_from_the_delay_tool(container: Container) -> None:
    ex = _executor(container)
    call = _call("create_support_ticket", _ticket_args("ORD-1001"))

    def validate(evidence: frozenset[tuple[str, str]] | None) -> ValidatedAction:
        return ex.validate(
            call, principal=ADMIN, signatures={}, rejected_fingerprints=[], delay_evidence=evidence
        )

    with pytest.raises(ActionInvalid) as none_reported:
        validate(frozenset())
    assert none_reported.value.error.category == ErrorCategory.VALIDATION
    with pytest.raises(ActionInvalid):  # reported for another customer only
        validate(frozenset({("5678", "ORD-1001")}))
    assert validate(frozenset({("1234", "ORD-1001")})).arguments["order_id"] == "ORD-1001"
    assert validate(None).arguments["order_id"] == "ORD-1001"  # check off (direct callers)
    general = _call("create_support_ticket", {**_ticket_args("ORD-1003"), "category": "GENERAL"})
    assert ex.validate(
        general,
        principal=ADMIN,
        signatures={},
        rejected_fingerprints=[],
        delay_evidence=frozenset(),
    )


def test_delay_evidence_comes_only_from_successful_delay_checks() -> None:
    from app.agents.nodes import delay_evidence

    def action(tool: str, status: str, output: dict[str, Any] | None) -> dict[str, Any]:
        return {"tool": tool, "status": status, "output": output}

    report = {"customer_id": "1234", "delayed_orders": [{"order_id": "ORD-1001"}]}
    state: Any = {
        "actions": [
            action("identify_delayed_orders", "SUCCEEDED", report),
            action("identify_delayed_orders", "FAILED", {**report, "customer_id": "9012"}),
            action("get_customer_orders", "SUCCEEDED", {**report, "customer_id": "5678"}),
        ]
    }
    assert delay_evidence(state) == frozenset({("1234", "ORD-1001")})


# ------------------------------------------------------------------ retry policy
async def test_idempotent_transient_failures_are_retried(container: Container) -> None:
    attempts = {"n": 0}
    original = container.registry.get("get_order_details").handler

    async def flaky(args: Any, ctx: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise TransientToolError("blip")
        return await original(args, ctx)

    container.registry.replace("get_order_details", handler=flaky)
    ex = _executor(container, max_retries=2)
    eid = await _make_execution(container)
    action = _validate(ex, _call("get_order_details", {"order_id": "ORD-1001"}))
    result = await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=None)
    assert result.status == ActionStatus.SUCCEEDED and result.attempts == 3


async def test_non_idempotent_tool_is_never_retried(container: Container) -> None:
    attempts = {"n": 0}

    async def failing(args: Any, ctx: Any) -> Any:
        attempts["n"] += 1
        raise TransientToolError("gateway blip")

    container.registry.replace("send_notification", handler=failing)
    ex = _executor(container, max_retries=3)
    eid = await _make_execution(container)
    action = _validate(
        ex, _call("send_notification", {"customer_id": "1234", "message": "hello there"})
    )
    result = await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=None)
    assert result.status == ActionStatus.FAILED and attempts["n"] == 1
    again = await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=None)
    assert again.error is not None and again.error.category == ErrorCategory.CONFLICT
    assert attempts["n"] == 1


async def test_timeout_of_non_idempotent_tool_reports_unknown_outcome(container: Container) -> None:
    async def slow(args: Any, ctx: Any) -> Any:
        await asyncio.sleep(1)

    container.registry.replace("send_notification", handler=slow, timeout_s=0.01)
    ex = _executor(container)
    eid = await _make_execution(container)
    action = _validate(
        ex, _call("send_notification", {"customer_id": "1234", "message": "hello there"})
    )
    result = await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=None)
    assert result.error is not None and result.error.category == ErrorCategory.TIMEOUT
    assert "outcome unknown" in result.error.message and result.attempts == 1


async def test_unknown_exceptions_are_not_leaked(container: Container) -> None:
    async def boom(args: Any, ctx: Any) -> Any:
        raise RuntimeError("password=hunter2 at db-internal:5432")

    container.registry.replace("get_order_details", handler=boom)
    ex = _executor(container)
    eid = await _make_execution(container)
    result = await ex.execute(
        _validate(ex, _call("get_order_details", {"order_id": "ORD-1001"})),
        execution_id=eid,
        principal=ADMIN,
        approval_id=None,
    )
    assert result.error is not None and result.error.message == "internal tool error"


# ------------------------------------------------------- idempotency and approvals
async def test_successful_call_is_not_repeated(container: Container) -> None:
    ex = _executor(container)
    eid = await _make_execution(container)
    action = _validate(ex, _call("get_customer_orders", {"customer_id": "1234"}))
    first = await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=None)
    second = await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=None)
    assert not first.reused_previous_result and second.reused_previous_result
    assert first.output == second.output


async def _approval(c: Container, eid: str, action: ValidatedAction, status: ApprovalStatus) -> str:
    async with c.uow_factory() as uow:
        row = await uow.approvals.add(
            ApprovalRequestRow(
                execution_id=eid,
                call_id=action.call.call_id,
                tool=action.spec.name,
                arguments=action.arguments,
                action_fingerprint=action.fingerprint,
                risk_level=action.spec.risk_level.value,
                reason="test",
                status=status.value,
                requested_by="ada",
                requested_at=c.clock.now(),
                expires_at=c.clock.now() + timedelta(hours=1),
            )
        )
        return row.id


def _ticket_args(order: str = "ORD-1001") -> dict[str, Any]:
    return {
        "customer_id": "1234",
        "order_id": order,
        "subject": f"Delayed order {order}",
        "description": "Delayed more than five days.",
    }


async def test_approval_is_consumed_once_and_bound_to_arguments(container: Container) -> None:
    ex = _executor(container)
    eid = await _make_execution(container)
    action = _validate(ex, _call("create_support_ticket", _ticket_args()))
    approval_id = await _approval(container, eid, action, ApprovalStatus.APPROVED)

    other = _validate(ex, _call("create_support_ticket", _ticket_args("ORD-1002"), "c2"))
    with pytest.raises(Conflict):  # approval was for different arguments
        await ex.execute(other, execution_id=eid, principal=ADMIN, approval_id=approval_id)

    result = await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=approval_id)
    assert result.status == ActionStatus.SUCCEEDED
    async with container.uow_factory() as uow:
        row = await uow.approvals.get(approval_id)
        assert row is not None and row.status == ApprovalStatus.CONSUMED.value
    # Replay through a different execution id (new idempotency key) still fails: consumed.
    eid2 = await _make_execution(container, "exec-2")
    with pytest.raises(Conflict):
        await ex.execute(action, execution_id=eid2, principal=ADMIN, approval_id=approval_id)


async def test_pending_or_rejected_approval_cannot_execute(container: Container) -> None:
    ex = _executor(container)
    eid = await _make_execution(container)
    action = _validate(ex, _call("create_support_ticket", _ticket_args()))
    for status in (ApprovalStatus.PENDING, ApprovalStatus.REJECTED):
        approval_id = await _approval(container, eid, action, status)
        with pytest.raises(Conflict):
            await ex.execute(action, execution_id=eid, principal=ADMIN, approval_id=approval_id)
    async with container.uow_factory() as uow:
        assert (
            await uow.tickets.find_open(
                rules.ticket_dedup_key("1234", "ORD-1001", rules.TicketCategory.DELAYED_ORDER)
            )
            is None
        )


# ---------------------------------------------------------------------- handlers
async def test_ticket_handler_invariants(container: Container) -> None:
    ex = _executor(container)
    eid = await _make_execution(container)

    async def run(args: dict[str, Any], cid: str) -> Any:
        a = _validate(ex, _call("create_support_ticket", args, cid))
        return await ex.execute(a, execution_id=eid, principal=ADMIN, approval_id=None)

    wrong_owner = await run({**_ticket_args(), "customer_id": "5678"}, "a")
    assert wrong_owner.error is not None and "does not belong" in wrong_owner.error.message
    not_delayed = await run(_ticket_args("ORD-1004"), "b")  # exactly 5 days
    assert not_delayed.error is not None and not_delayed.error.category == ErrorCategory.VALIDATION
    missing = await run(_ticket_args("ORD-9999"), "c")
    assert missing.error is not None and missing.error.category == ErrorCategory.NOT_FOUND

    created = await run(_ticket_args(), "d")
    assert created.output is not None and created.output["created"] is True
    # Another execution asking for the same ticket gets the existing one.
    eid2 = await _make_execution(container, "exec-2")
    a2 = _validate(ex, _call("create_support_ticket", _ticket_args(), "e"))
    dup = await ex.execute(a2, execution_id=eid2, principal=ADMIN, approval_id=None)
    assert dup.output is not None and dup.output["created"] is False
    assert dup.output["ticket_id"] == created.output["ticket_id"]
    audit = [e.action for e in await _audit(container)]
    assert "ticket.create" in audit and "ticket.create.deduplicated" in audit


async def test_return_only_ticket_call_never_creates(container: Container) -> None:
    """may_create=False is used when approval was skipped because a ticket was open."""
    ex = _executor(container)
    eid = await _make_execution(container)

    async def run(cid: str, *, may_create: bool) -> Any:
        a = _validate(ex, _call("create_support_ticket", _ticket_args(), cid))
        return await ex.execute(
            a, execution_id=eid, principal=ADMIN, approval_id=None, may_create=may_create
        )

    # No open ticket: return-only mode refuses instead of creating one without approval.
    refused = await run("a", may_create=False)
    assert refused.error is not None and refused.error.category == ErrorCategory.CONFLICT
    assert not await _open_tickets(container)

    created = await run("b", may_create=True)
    assert created.output is not None and created.output["created"] is True
    eid2 = await _make_execution(container, "exec-2")
    a2 = _validate(ex, _call("create_support_ticket", _ticket_args(), "c"))
    returned = await ex.execute(
        a2, execution_id=eid2, principal=ADMIN, approval_id=None, may_create=False
    )
    assert returned.output is not None and returned.output["created"] is False
    assert returned.output["ticket_id"] == created.output["ticket_id"]

    # The ticket is closed between the check and the call: still nothing is created.
    async with container.uow_factory() as uow:
        await uow.tickets.close(created.output["ticket_id"])
    eid3 = await _make_execution(container, "exec-3")
    a3 = _validate(ex, _call("create_support_ticket", _ticket_args(), "d"))
    closed = await ex.execute(
        a3, execution_id=eid3, principal=ADMIN, approval_id=None, may_create=False
    )
    assert closed.error is not None and closed.error.category == ErrorCategory.CONFLICT
    assert not await _open_tickets(container)


async def _open_tickets(c: Container) -> list[Any]:
    """Open tickets of customer 1234 (the seed has one for 5678)."""
    from sqlalchemy import select

    from app.infrastructure.database.models import SupportTicketRow

    async with c.uow_factory() as uow:
        rows = await uow.session.scalars(
            select(SupportTicketRow).where(
                SupportTicketRow.open_dedup_key.is_not(None),
                SupportTicketRow.customer_id == "1234",
            )
        )
        return list(rows.all())


async def _audit(c: Container) -> list[Any]:
    from sqlalchemy import select

    from app.infrastructure.database.models import AuditEventRow

    async with c.uow_factory() as uow:
        return list((await uow.session.scalars(select(AuditEventRow))).all())


async def test_identify_delayed_orders_reads_the_store(container: Container) -> None:
    ex = _executor(container)
    eid = await _make_execution(container)
    a = _validate(ex, _call("identify_delayed_orders", {"customer_id": "1234"}))
    out = (await ex.execute(a, execution_id=eid, principal=ADMIN, approval_id=None)).output
    assert out is not None
    # No status filter: the SHIPPED late order counts too.
    assert [d["order_id"] for d in out["delayed_orders"]] == ["ORD-1001", "ORD-1006", "ORD-1002"]
    assert out["as_of"] == "2026-12-01"


async def test_notification_is_simulated_and_audited(container: Container) -> None:
    ex = _executor(container)
    eid = await _make_execution(container)
    a = _validate(ex, _call("send_notification", {"customer_id": "1234", "message": "hello there"}))
    out = (await ex.execute(a, execution_id=eid, principal=ADMIN, approval_id=None)).output
    assert out is not None and out["status"] == "SIMULATED"
    assert any(e.action == "notification.send.simulated" for e in await _audit(container))
