import json
from typing import Any

import pytest
from pydantic import ValidationError

from app.agents.executor import parse_tool_call
from app.agents.planner import PLAN_SCHEMA, parse_plan
from app.domain.agent import AgentExecutionPlan
from app.domain.enums import RiskLevel
from app.domain.errors import LLMOutputError, ToolUnavailable, ValidationFailed
from app.llm.base import LLMToolCall, estimate_cost_usd
from app.tools.implementations import build_registry
from app.tools.registry import ToolSpec
from app.tools.schemas import (
    CreateSupportTicketInput,
    GetCustomerOrdersInput,
    IdentifyDelayedOrdersInput,
)


def _plan(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "goal": "g",
        "customer_id": "1234",
        "actions": [
            {"step": 1, "tool": "get_customer_orders", "purpose": "p", "depends_on": []},
            {"step": 2, "tool": "identify_delayed_orders", "purpose": "p", "depends_on": [1]},
        ],
        "success_criteria": [],
    }
    base.update(overrides)
    return base


# ----------------------------------------------------------------------- registry
def test_registry_has_the_six_tools_with_expected_risk() -> None:
    reg = build_registry()
    assert reg.names() == [
        "create_support_ticket",
        "get_customer_orders",
        "get_order_details",
        "get_ticket_status",
        "identify_delayed_orders",
        "send_notification",
    ]
    risks = {t.name: t.risk_level for t in reg.all()}
    assert risks["get_customer_orders"] == RiskLevel.LOW
    assert risks["create_support_ticket"] == RiskLevel.MEDIUM
    assert risks["send_notification"] == RiskLevel.HIGH
    assert not reg.get("send_notification").idempotent


def test_ticket_risk_is_configurable() -> None:
    assert (
        build_registry(ticket_risk=RiskLevel.HIGH).get("create_support_ticket").risk_level == "HIGH"
    )


def test_unknown_and_disabled_tools() -> None:
    reg = build_registry(disabled={"send_notification"})
    with pytest.raises(ValidationFailed):
        reg.get("rm_rf")
    with pytest.raises(ToolUnavailable):
        reg.get("send_notification")
    assert "send_notification" not in [t["function"]["name"] for t in reg.openai_tools()]


def test_duplicate_or_bad_names_refused() -> None:
    reg = build_registry()
    spec = reg.get("get_order_details")
    with pytest.raises(ValueError, match="already registered"):
        reg.register(spec)
    with pytest.raises(ValueError, match="invalid tool name"):
        reg.register(ToolSpec(**{**spec.__dict__, "name": "drop table"}))


def test_openai_definitions_are_strict() -> None:
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node.get("properties", {}))
            assert "default" not in node
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for tool in build_registry().openai_tools():
        assert tool["function"]["strict"] is True
        walk(tool["function"]["parameters"])
    walk(PLAN_SCHEMA.schema)


# ------------------------------------------------------------------- tool schemas
@pytest.mark.parametrize(
    "bad",
    [
        {"customer_id": "1234'; DROP TABLE orders;--"},
        {"customer_id": "../../etc/passwd"},
        {"customer_id": ""},
        {"customer_id": "1234", "role": "admin"},
        {"customer_id": "1234", "status": "LOST"},
    ],
)
def test_get_orders_input_rejects_hostile_values(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        GetCustomerOrdersInput.model_validate(bad)


def test_delay_threshold_bounds() -> None:
    with pytest.raises(ValidationError):
        IdentifyDelayedOrdersInput.model_validate({"customer_id": "1", "threshold_days": -1})
    assert IdentifyDelayedOrdersInput.model_validate({"customer_id": "1"}).threshold_days == 5


def test_ticket_input_requires_valid_order_and_text() -> None:
    with pytest.raises(ValidationError):
        CreateSupportTicketInput.model_validate(
            {"customer_id": "1", "order_id": "1001", "subject": "s", "description": "d"}
        )


# --------------------------------------------------------------- structured plans
def test_plan_must_be_sequential_and_depend_backwards() -> None:
    with pytest.raises(ValidationError):
        AgentExecutionPlan.model_validate(_plan(actions=[{"step": 2, "tool": "x", "purpose": "p"}]))
    with pytest.raises(ValidationError):
        AgentExecutionPlan.model_validate(
            _plan(actions=[{"step": 1, "tool": "x", "purpose": "p", "depends_on": [1]}])
        )
    with pytest.raises(ValidationError):
        AgentExecutionPlan.model_validate(_plan(unexpected="field"))
    with pytest.raises(ValidationError):
        AgentExecutionPlan.model_validate(_plan(actions=[]))


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "empty"),
        ('{"goal": "x", "actions": [', "not valid JSON"),
        (json.dumps({"goal": "x"}), "schema"),
        (
            json.dumps(_plan(actions=[{"step": 1, "tool": "shell", "purpose": "p"}])),
            "unknown tools",
        ),
        (json.dumps(_plan(customer_id="9999")), "targets customer"),
        (
            json.dumps(_plan(actions=[{"step": 1, "tool": "get_order_details", "purpose": 3}])),
            "schema",
        ),
    ],
)
def test_parse_plan_errors(raw: str, message: str) -> None:
    with pytest.raises(LLMOutputError, match=message):
        parse_plan(raw, build_registry(), expected_customer="1234")


def test_parse_plan_ok() -> None:
    plan = parse_plan(json.dumps(_plan()), build_registry(), expected_customer="1234")
    assert [a.tool for a in plan.actions] == ["get_customer_orders", "identify_delayed_orders"]


# ------------------------------------------------------------------- tool calls
@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ('{"customer_id": "1"}', None),
        ("", None),
        ("{customer_id: 1}", "invalid JSON"),
        ("[1, 2]", "must be an object"),
    ],
)
def test_parse_tool_call(raw: str, error: str | None) -> None:
    call = parse_tool_call(LLMToolCall(id="c1", name="get_customer_orders", arguments=raw))
    if error is None:
        assert call.arguments_error is None
    else:
        assert call.arguments_error is not None and error in call.arguments_error


def test_cost_estimate() -> None:
    assert estimate_cost_usd("gpt-4.1-mini", 1_000_000, 1_000_000) == pytest.approx(2.0)
    assert estimate_cost_usd("gpt-4.1-mini-2025-04-14", 1_000_000, 0) == pytest.approx(0.4)
    assert estimate_cost_usd("unknown-model", 10, 10) == 0.0
    assert estimate_cost_usd("x", 1_000_000, 0, {"x": {"input": 1.0, "output": 0}}) == 1.0
