"""Planning: one structured-output call, parsed and checked, with one repair attempt."""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from app.agents.prompts import planner_prompt
from app.agents.state import Counters
from app.domain.agent import AgentExecutionPlan
from app.domain.errors import LLMOutputError
from app.llm.base import Message, ResponseSchema
from app.llm.gateway import LLMGateway
from app.llm.json_schema import strict_schema
from app.tools.registry import ToolRegistry

PLAN_SCHEMA = ResponseSchema(name="agent_execution_plan", schema=strict_schema(AgentExecutionPlan))


def parse_plan(
    raw: str | None, registry: ToolRegistry, expected_customer: str | None
) -> AgentExecutionPlan:
    """Raise LLMOutputError with a message the model can act on."""
    if not raw or not raw.strip():
        raise LLMOutputError("plan response was empty")
    try:
        data: Any = json.loads(raw)
    except ValueError as exc:
        raise LLMOutputError(f"plan is not valid JSON: {exc}") from None
    try:
        plan = AgentExecutionPlan.model_validate(data)
    except ValidationError as exc:
        errors = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:5]
        )
        raise LLMOutputError(f"plan does not match the schema: {errors}") from None
    unknown = sorted({a.tool for a in plan.actions if not registry.has(a.tool)})
    if unknown:
        raise LLMOutputError(f"plan uses unknown tools {unknown}; available {registry.names()}")
    if expected_customer and plan.customer_id and plan.customer_id != expected_customer:
        raise LLMOutputError(
            f"plan targets customer '{plan.customer_id}' but the instruction names "
            f"'{expected_customer}'"
        )
    return plan


class Planner:
    def __init__(self, gateway: LLMGateway, registry: ToolRegistry, max_attempts: int = 2) -> None:
        self._gateway = gateway
        self._registry = registry
        self._max_attempts = max_attempts

    async def plan(
        self,
        *,
        execution_id: str,
        user_message: str,
        expected_customer: str | None,
        counters: Counters,
    ) -> tuple[AgentExecutionPlan, int]:
        """Return (plan, attempts). Raises LLMOutputError after the last failed attempt."""
        tools = [(t.name, t.description) for t in self._registry.all()]
        messages: list[Message] = [
            {"role": "system", "content": planner_prompt(tools)},
            {"role": "user", "content": user_message},
        ]
        last_error: LLMOutputError | None = None
        for attempt in range(1, self._max_attempts + 1):
            response = await self._gateway.call(
                purpose="plan",
                execution_id=execution_id,
                counters=counters,
                messages=messages,
                response_schema=PLAN_SCHEMA,
            )
            try:
                return parse_plan(response.content, self._registry, expected_customer), attempt
            except LLMOutputError as exc:
                last_error = exc
                messages = [
                    *messages,
                    {"role": "assistant", "content": (response.content or "")[:4000]},
                    {
                        "role": "user",
                        "content": f"That plan was rejected: {exc.message}. "
                        "Return a corrected plan as JSON matching the schema.",
                    },
                ]
        assert last_error is not None
        raise last_error
