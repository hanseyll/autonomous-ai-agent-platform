"""End-to-end over HTTP with the real background runner: the client polls, exactly as the
UI does. Success is judged on the system of record (tickets, approvals), not on 2xx codes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.container import Container
from app.core.clock import FixedClock
from app.domain.errors import TransientToolError
from app.evaluations.scenarios import MAIN_INSTRUCTION
from app.infrastructure.database.models import SupportTicketRow
from app.main import create_app
from app.tools.registry import ToolRegistry
from tests.conftest import APPROVER_KEY, OPERATOR_KEY, auth, make_container, make_settings

BASE = "/api/v1/agent/executions"
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED"}


class Env:
    def __init__(self, client: httpx.AsyncClient, container: Container) -> None:
        self.client = client
        self.container = container

    async def start(self, instruction: str = MAIN_INSTRUCTION) -> str:
        r = await self.client.post(
            BASE, json={"instruction": instruction}, headers=auth(OPERATOR_KEY)
        )
        assert r.status_code == 202, r.text
        return str(r.json()["id"])

    async def wait(self, eid: str, until: set[str], limit_s: float = 10.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + limit_s
        while True:
            body: dict[str, Any] = (
                await self.client.get(f"{BASE}/{eid}", headers=auth(OPERATOR_KEY))
            ).json()
            if body["status"] in until:
                return body
            assert asyncio.get_running_loop().time() < deadline, body["status"]
            await asyncio.sleep(0.02)

    async def decide(self, eid: str, action: str, approval_id: str) -> None:
        r = await self.client.post(
            f"{BASE}/{eid}/{action}", json={"approval_id": approval_id}, headers=auth(APPROVER_KEY)
        )
        assert r.status_code == 202, r.text

    async def tickets(self, customer: str) -> list[SupportTicketRow]:
        async with self.container.uow_factory() as uow:
            stmt = select(SupportTicketRow).where(SupportTicketRow.customer_id == customer)
            return list((await uow.session.scalars(stmt)).all())


async def _env(
    tmp_path: Path, clock: FixedClock, hook: Callable[[ToolRegistry], None] | None = None
) -> AsyncIterator[Env]:
    container = await make_container(make_settings(tmp_path, execution_mode="background"), clock)
    if hook:
        hook(container.registry)
    app = create_app(container=container)
    app.state.container = container
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://e2e"
    ) as c:
        yield Env(c, container)
    await container.service.wait_idle()
    await container.close()


@pytest.fixture
async def env(tmp_path: Path, clock: FixedClock) -> AsyncIterator[Env]:
    async for e in _env(tmp_path, clock):
        yield e


async def test_full_workflow_approve_and_resume(env: Env) -> None:
    eid = await env.start()
    waiting = await env.wait(eid, {"AWAITING_APPROVAL"})
    assert not await env.tickets("1234")  # nothing written before a human decides
    await env.decide(eid, "approve", waiting["pending_approval"]["id"])
    waiting2 = await env.wait(eid, {"AWAITING_APPROVAL", *TERMINAL})
    while (
        waiting2["status"] == "AWAITING_APPROVAL"
        and waiting2["pending_approval"]["id"] == waiting["pending_approval"]["id"]
    ):
        waiting2 = await env.wait(eid, {"AWAITING_APPROVAL", *TERMINAL})
    await env.decide(eid, "approve", waiting2["pending_approval"]["id"])
    done = await env.wait(eid, TERMINAL)
    assert done["status"] == "COMPLETED" and done["final_response"]["outcome"] == "completed"
    tickets = await env.tickets("1234")
    assert sorted(t.order_id or "" for t in tickets) == ["ORD-1001", "ORD-1002"]
    assert sorted(done["final_response"]["data"]["tickets_verified"]) == sorted(
        t.id for t in tickets
    )
    labels = {a["status"] for a in done["actions"]}
    assert labels == {"SUCCEEDED"}


async def test_rejection_never_executes(env: Env) -> None:
    eid = await env.start()
    first = await env.wait(eid, {"AWAITING_APPROVAL"})
    await env.decide(eid, "reject", first["pending_approval"]["id"])
    second = await env.wait(eid, {"AWAITING_APPROVAL", *TERMINAL})
    while (
        second["pending_approval"]
        and second["pending_approval"]["id"] == first["pending_approval"]["id"]
    ):
        second = await env.wait(eid, {"AWAITING_APPROVAL", *TERMINAL})
    await env.decide(eid, "reject", second["pending_approval"]["id"])
    done = await env.wait(eid, TERMINAL)
    assert not await env.tickets("1234")
    assert done["final_response"]["outcome"] == "partial"
    assert done["final_response"]["data"]["actions_rejected"] == 2
    assert "rejected by a human" in done["final_response"]["summary"]


async def test_tool_failure_is_contained(tmp_path: Path, clock: FixedClock) -> None:
    def break_tickets(reg: ToolRegistry) -> None:
        async def down(args: Any, ctx: Any) -> Any:
            raise TransientToolError("ticketing system down")

        reg.replace("create_support_ticket", handler=down)

    async for env in _env(tmp_path, clock, break_tickets):
        eid = await env.start()
        for _ in range(2):
            w = await env.wait(eid, {"AWAITING_APPROVAL", *TERMINAL})
            if w["status"] != "AWAITING_APPROVAL":
                break
            await env.decide(eid, "approve", w["pending_approval"]["id"])
            await asyncio.sleep(0.05)
        done = await env.wait(eid, TERMINAL)
        assert done["status"] == "COMPLETED" and done["final_response"]["outcome"] == "partial"
        failed = [a for a in done["actions"] if a["status"] == "FAILED"]
        assert len(failed) == 2 and failed[0]["error"]["category"] == "TRANSIENT"
        assert not await env.tickets("1234")
        assert done["final_response"]["data"]["tickets_created"] == []


async def test_duplicate_prevention_across_executions(env: Env) -> None:
    for _ in range(2):
        eid = await env.start()
        seen: set[str] = set()
        while True:
            body = await env.wait(eid, {"AWAITING_APPROVAL", *TERMINAL})
            if body["status"] in TERMINAL:
                break
            pid = body["pending_approval"]["id"]
            if pid not in seen:
                seen.add(pid)
                await env.decide(eid, "approve", pid)
            await asyncio.sleep(0.02)
        assert body["status"] == "COMPLETED"
    assert len(await env.tickets("1234")) == 2
    assert len(body["final_response"]["data"]["tickets_already_open"]) == 2


async def test_cancel_while_running(tmp_path: Path, clock: FixedClock) -> None:
    def slow_orders(reg: ToolRegistry) -> None:
        original = reg.get("get_customer_orders").handler

        async def slow(args: Any, ctx: Any) -> Any:
            await asyncio.sleep(0.3)
            return await original(args, ctx)

        reg.replace("get_customer_orders", handler=slow)

    async for env in _env(tmp_path, clock, slow_orders):
        eid = await env.start()
        await env.wait(eid, {"RUNNING"})
        r = await env.client.post(f"{BASE}/{eid}/cancel", headers=auth(OPERATOR_KEY))
        assert r.status_code == 202
        done = await env.wait(eid, TERMINAL)
        assert done["status"] == "CANCELLED" and done["stop_reason"] == "cancelled"
        tools_run = [a["tool"] for a in done["actions"] if a["status"] == "SUCCEEDED"]
        assert "create_support_ticket" not in tools_run
        assert not await env.tickets("1234")
