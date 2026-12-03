"""HTTP API: auth, status codes, error shape, pagination, approvals through the API."""

from __future__ import annotations

from pathlib import Path

import httpx

from app.container import Container
from app.core.clock import FixedClock
from app.evaluations.scenarios import MAIN_INSTRUCTION
from app.main import create_app
from tests.conftest import (
    ADMIN_KEY,
    APPROVER_KEY,
    OPERATOR_KEY,
    VIEWER_KEY,
    auth,
    make_container,
    make_settings,
)

BASE = "/api/v1/agent/executions"


def _error(resp: httpx.Response, code: str) -> None:
    body = resp.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert {"message", "details", "request_id"} <= set(body["error"])


async def test_health_is_public(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["database"] == "ok" and body["llm_provider"] == "mock"
    assert resp.headers["x-content-type-options"] == "nosniff"


async def test_auth_required_and_permissions(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/tools")
    assert r.status_code == 401
    _error(r, "unauthenticated")
    r = await client.get("/api/v1/tools", headers=auth("not-a-real-key-123456"))
    assert r.status_code == 401
    r = await client.post(BASE, json={"instruction": "x"}, headers=auth(VIEWER_KEY))
    assert r.status_code == 403
    _error(r, "forbidden")
    r = await client.get("/api/v1/tools", headers={"X-API-Key": VIEWER_KEY})
    assert r.status_code == 200


async def test_tools_catalogue(client: httpx.AsyncClient) -> None:
    tools = {
        t["name"]: t for t in (await client.get("/api/v1/tools", headers=auth(VIEWER_KEY))).json()
    }
    assert len(tools) == 6
    assert tools["send_notification"]["risk_level"] == "HIGH"
    assert tools["send_notification"]["requires_approval"] is True
    assert tools["get_customer_orders"]["requires_approval"] is False
    assert "customer_id" in tools["get_customer_orders"]["input_schema"]["properties"]


async def test_validation_and_not_found_errors(client: httpx.AsyncClient) -> None:
    r = await client.post(BASE, json={"instruction": ""}, headers=auth(OPERATOR_KEY))
    assert r.status_code == 422
    _error(r, "validation_error")
    r = await client.post(
        BASE, json={"instruction": "x", "admin": True}, headers=auth(OPERATOR_KEY)
    )
    assert r.status_code == 422
    r = await client.get(f"{BASE}/does-not-exist", headers=auth(VIEWER_KEY))
    assert r.status_code == 404
    _error(r, "not_found")
    r = await client.get(f"{BASE}?page=0", headers=auth(VIEWER_KEY))
    assert r.status_code == 422


async def test_full_flow_over_http(client: httpx.AsyncClient, container: Container) -> None:
    r = await client.post(BASE, json={"instruction": MAIN_INSTRUCTION}, headers=auth(OPERATOR_KEY))
    assert r.status_code == 202
    body = r.json()
    eid = body["id"]
    assert r.headers["location"] == f"{BASE}/{eid}"
    assert body["status"] == "AWAITING_APPROVAL"
    assert body["plan"]["actions"][0]["tool"] == "get_customer_orders"
    pending = body["pending_approval"]
    assert (
        pending["tool"] == "create_support_ticket"
        and pending["arguments"]["order_id"] == "ORD-1001"
    )

    # The operator who started it cannot approve (no permission; self-approval also disabled).
    r = await client.post(f"{BASE}/{eid}/approve", json={}, headers=auth(OPERATOR_KEY))
    assert r.status_code == 403
    # Wrong approval id is refused.
    r = await client.post(
        f"{BASE}/{eid}/approve", json={"approval_id": "nope"}, headers=auth(APPROVER_KEY)
    )
    assert r.status_code == 409
    _error(r, "conflict")

    r = await client.post(
        f"{BASE}/{eid}/approve",
        json={"approval_id": pending["id"], "comment": "ok"},
        headers=auth(APPROVER_KEY),
    )
    assert r.status_code == 202
    second = r.json()["pending_approval"]
    assert second["arguments"]["order_id"] == "ORD-1002"
    # Replay of the first approval is refused.
    r = await client.post(
        f"{BASE}/{eid}/approve", json={"approval_id": pending["id"]}, headers=auth(APPROVER_KEY)
    )
    assert r.status_code == 409

    r = await client.post(
        f"{BASE}/{eid}/approve", json={"approval_id": second["id"]}, headers=auth(APPROVER_KEY)
    )
    done = r.json()
    assert done["status"] == "COMPLETED"
    assert done["final_response"]["outcome"] == "completed"
    assert len(done["final_response"]["data"]["tickets_created"]) == 2
    assert {a["decided_by"] for a in done["approvals"]} == {"arjun"}
    assert {a["status"] for a in done["approvals"]} == {"CONSUMED"}
    assert done["metrics"]["tool_calls"] == 6 and done["metrics"]["llm_calls"] >= 5

    r = await client.post(f"{BASE}/{eid}/cancel", headers=auth(OPERATOR_KEY))
    assert r.status_code == 409  # already terminal

    steps = (await client.get(f"{BASE}/{eid}/steps?page_size=5", headers=auth(VIEWER_KEY))).json()
    assert steps["total"] > 20 and len(steps["items"]) == 5
    assert steps["items"][0]["node"] == "understand_request"
    page2 = (
        await client.get(f"{BASE}/{eid}/steps?page=2&page_size=5", headers=auth(VIEWER_KEY))
    ).json()
    assert page2["items"][0]["sequence"] == 6

    listing = (await client.get(BASE, headers=auth(VIEWER_KEY))).json()
    assert listing["total"] == 1 and listing["items"][0]["outcome"] == "completed"

    summary = (await client.get("/api/v1/metrics/summary", headers=auth(VIEWER_KEY))).json()
    assert summary["finished"] == 1 and summary["task_success_rate"] == 1.0

    memory = (await client.get("/api/v1/memory/customer:1234", headers=auth(ADMIN_KEY))).json()
    assert memory[0]["key"] == "last_delay_check"
    assert memory[0]["value"]["delayed_order_ids"] == ["ORD-1001", "ORD-1002"]
    assert (
        await client.get("/api/v1/memory/customer:1234", headers=auth(VIEWER_KEY))
    ).status_code == 403
    deleted = await client.delete("/api/v1/memory/customer:1234", headers=auth(ADMIN_KEY))
    assert deleted.json() == {"deleted": 1}


async def test_reject_and_cancel_over_http(client: httpx.AsyncClient) -> None:
    eid = (
        await client.post(BASE, json={"instruction": MAIN_INSTRUCTION}, headers=auth(OPERATOR_KEY))
    ).json()["id"]
    r = await client.post(
        f"{BASE}/{eid}/reject", json={"comment": "no"}, headers=auth(APPROVER_KEY)
    )
    assert r.status_code == 202 and r.json()["status"] == "AWAITING_APPROVAL"  # second ticket
    r = await client.post(f"{BASE}/{eid}/cancel", headers=auth(OPERATOR_KEY))
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "CANCELLED" and body["final_response"]["outcome"] == "cancelled"
    statuses = sorted(a["status"] for a in body["approvals"])
    assert statuses == ["EXPIRED", "REJECTED"]
    actions = {
        a["arguments"].get("order_id"): a["status"]
        for a in body["actions"]
        if a["tool"] == "create_support_ticket"
    }
    assert actions == {"ORD-1001": "REJECTED", "ORD-1002": "CANCELLED"}
    r = await client.post(f"{BASE}/{eid}/approve", json={}, headers=auth(APPROVER_KEY))
    assert r.status_code == 409


async def test_idempotency_key_header_and_rate_limit(tmp_path: Path, clock: FixedClock) -> None:
    c = await make_container(make_settings(tmp_path, rate_limit_per_minute=2), clock)
    app = create_app(container=c)
    app.state.container = c
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        h = {**auth(OPERATOR_KEY), "Idempotency-Key": "req-1"}
        a = (
            await client.post(
                BASE, json={"instruction": "List all orders for customer 1234"}, headers=h
            )
        ).json()
        b = (
            await client.post(
                BASE, json={"instruction": "List all orders for customer 1234"}, headers=h
            )
        ).json()
        assert a["id"] == b["id"]
        r = await client.post(
            BASE,
            json={"instruction": "List all orders for customer 1234"},
            headers=auth(OPERATOR_KEY),
        )
        assert r.status_code == 429
        _error(r, "rate_limited")
    await c.close()


async def test_self_approval_refused_when_disabled(client: httpx.AsyncClient) -> None:
    # ada (admin) may start runs and decide approvals, but not on a run they started themselves when
    # ALLOW_SELF_APPROVAL is false (the test default).
    r = await client.post(BASE, json={"instruction": MAIN_INSTRUCTION}, headers=auth(ADMIN_KEY))
    eid = r.json()["id"]
    assert r.json()["status"] == "AWAITING_APPROVAL"
    r = await client.post(f"{BASE}/{eid}/approve", json={}, headers=auth(ADMIN_KEY))
    assert r.status_code == 403
    _error(r, "forbidden")
    r = await client.post(f"{BASE}/{eid}/approve", json={}, headers=auth(APPROVER_KEY))
    assert r.status_code == 202
