"""Short-term memory: the state of one execution.

It is a JSON-serializable TypedDict so that LangGraph can pass it between nodes and the
orchestrator can persist it verbatim in `agent_executions.state` after every node. That
snapshot is what makes interrupt/resume possible across processes and restarts.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, TypedDict

from app.domain.enums import ExecutionStatus


class Counters(TypedDict):
    iterations: int
    llm_calls: int
    tool_calls: int
    invalid_actions: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    llm_ms: float
    tool_ms: float


class AgentState(TypedDict, total=False):
    execution_id: str
    instruction: str
    principal: dict[str, Any]
    customer_scope: str | None
    messages: list[dict[str, Any]]
    plan: dict[str, Any] | None
    planned_tools: list[str]
    pending_calls: list[dict[str, Any]]
    current: dict[str, Any] | None
    actions: list[dict[str, Any]]
    signatures: dict[str, int]
    rejected_fingerprints: list[str]
    counters: Counters
    status: str
    stop_reason: str | None
    error: dict[str, Any] | None
    resume: dict[str, Any] | None
    model_text: str | None
    final_response: dict[str, Any] | None
    warnings: list[str]
    memories: list[dict[str, Any]]
    started_at: str
    deadline_at: str
    prompt_version: str


def new_counters() -> Counters:
    return Counters(
        iterations=0,
        llm_calls=0,
        tool_calls=0,
        invalid_actions=0,
        prompt_tokens=0,
        completion_tokens=0,
        cost_usd=0.0,
        llm_ms=0.0,
        tool_ms=0.0,
    )


def initial_state(
    *,
    execution_id: str,
    instruction: str,
    principal: dict[str, Any],
    now: datetime,
    timeout_s: float,
    prompt_version: str,
) -> AgentState:
    return AgentState(
        execution_id=execution_id,
        instruction=instruction,
        principal=principal,
        customer_scope=None,
        messages=[],
        plan=None,
        planned_tools=[],
        pending_calls=[],
        current=None,
        actions=[],
        signatures={},
        rejected_fingerprints=[],
        counters=new_counters(),
        status=ExecutionStatus.PENDING.value,
        stop_reason=None,
        error=None,
        resume=None,
        model_text=None,
        final_response=None,
        warnings=[],
        memories=[],
        started_at=now.isoformat(),
        deadline_at=(now + timedelta(seconds=timeout_s)).isoformat(),
        prompt_version=prompt_version,
    )


def upsert_action(actions: list[dict[str, Any]], record: dict[str, Any]) -> list[dict[str, Any]]:
    """Insert or replace (in place) the action record with the same call_id."""
    for i, existing in enumerate(actions):
        if existing["call_id"] == record["call_id"]:
            out = list(actions)
            out[i] = record
            return out
    return [*actions, record]
