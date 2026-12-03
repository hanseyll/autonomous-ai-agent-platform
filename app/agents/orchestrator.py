"""The LangGraph state machine and its persistence wrapper.

Graph (conditional edges dashed in docs/architecture/agent-execution-lifecycle.md):

  START ─┬─> understand_request ─> plan_execution ─> select_action ─┬─> validate_action
         │                                                          └─> generate_response
         ├─> execute_tool        (resume after APPROVED)
         ├─> evaluate_result     (resume after REJECTED)
         └─> continue_or_finish  (resume after CANCEL while waiting)

  validate_action ─┬─> approval_required ─┬─> request_approval ─> END   (interrupt)
                   │                      └─> execute_tool ─> evaluate_result
                   └─> evaluate_result (invalid action: error fed back to the model)
  evaluate_result ─> continue_or_finish ─┬─> validate_action (queued calls)
                                         ├─> select_action
                                         └─> generate_response ─> END

Interrupt/resume is explicit: `request_approval` routes to END with the execution in
AWAITING_APPROVAL and the full state persisted. The approval API records the decision in
that state and re-invokes the graph; the START router sends it to the right node. We use
our own Postgres tables rather than a LangGraph checkpointer so the approval record, the
audit log and the resumable state live in one transactional store (ADR-001).
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.graph import END, START, StateGraph

from app.agents.nodes import AgentNodes, NodeOutput
from app.agents.state import AgentState
from app.core.clock import Clock
from app.core.logging import get_logger, redact
from app.domain.enums import ActionStatus, ExecutionStatus
from app.infrastructure.repositories.uow import UnitOfWork, UnitOfWorkFactory

log = get_logger(__name__)

NODE_NAMES = (
    "understand_request",
    "plan_execution",
    "select_action",
    "validate_action",
    "approval_required",
    "request_approval",
    "execute_tool",
    "evaluate_result",
    "continue_or_finish",
    "generate_response",
)

NodeFn = Callable[[AgentState, UnitOfWork], Awaitable[NodeOutput]]


# ------------------------------------------------------------------------- routers
def route_start(state: AgentState) -> str:
    resume = state.get("resume") or {}
    decision = resume.get("decision")
    if decision == "approved":
        return "execute_tool"
    if decision == "rejected":
        return "evaluate_result"
    if decision == "cancelled":
        return "continue_or_finish"
    return "understand_request"


def route_after_understand(state: AgentState) -> str:
    return "generate_response" if state.get("stop_reason") else "plan_execution"


def route_after_plan(state: AgentState) -> str:
    return "generate_response" if state.get("stop_reason") else "select_action"


def route_after_select(state: AgentState) -> str:
    if state.get("stop_reason"):
        return "generate_response"
    if state.get("pending_calls"):
        return "validate_action"
    return "continue_or_finish"  # empty reply: nudged, ask again


def route_after_validate(state: AgentState) -> str:
    cur = state.get("current") or {}
    if cur.get("status") == ActionStatus.INVALID.value:
        return "evaluate_result"
    return "approval_required"


def route_after_approval_check(state: AgentState) -> str:
    cur = state.get("current") or {}
    return "request_approval" if cur.get("needs_approval") else "execute_tool"


def route_after_continue(state: AgentState) -> str:
    if state.get("stop_reason"):
        return "generate_response"
    if state.get("pending_calls"):
        return "validate_action"
    return "select_action"


def route_after_execute(state: AgentState) -> str:
    return "evaluate_result"


class Orchestrator:
    def __init__(self, nodes: AgentNodes, uow_factory: UnitOfWorkFactory, clock: Clock) -> None:
        self._nodes = nodes
        self._uow = uow_factory
        self._clock = clock
        self.graph = self._build()

    def _build(self) -> Any:
        g: StateGraph[AgentState] = StateGraph(AgentState)
        for name in NODE_NAMES:
            # LangGraph's overloads cannot type a closure over a TypedDict; behaviour is tested.
            g.add_node(name, self._wrap(name, getattr(self._nodes, name)))  # type: ignore[call-overload]
        g.add_conditional_edges(
            START,
            route_start,
            ["understand_request", "execute_tool", "evaluate_result", "continue_or_finish"],
        )
        g.add_conditional_edges(
            "understand_request", route_after_understand, ["plan_execution", "generate_response"]
        )
        g.add_conditional_edges(
            "plan_execution", route_after_plan, ["select_action", "generate_response"]
        )
        g.add_conditional_edges(
            "select_action",
            route_after_select,
            ["validate_action", "continue_or_finish", "generate_response"],
        )
        g.add_conditional_edges(
            "validate_action", route_after_validate, ["approval_required", "evaluate_result"]
        )
        g.add_conditional_edges(
            "approval_required", route_after_approval_check, ["request_approval", "execute_tool"]
        )
        g.add_edge("request_approval", END)
        g.add_conditional_edges("execute_tool", route_after_execute, ["evaluate_result"])
        g.add_edge("evaluate_result", "continue_or_finish")
        g.add_conditional_edges(
            "continue_or_finish",
            route_after_continue,
            ["validate_action", "select_action", "generate_response"],
        )
        g.add_edge("generate_response", END)
        return g.compile()

    def mermaid(self) -> str:
        return str(self.graph.get_graph().draw_mermaid())

    def _wrap(self, name: str, fn: NodeFn) -> Callable[[AgentState], Awaitable[dict[str, Any]]]:
        async def node(state: AgentState) -> dict[str, Any]:
            started_at = self._clock.now()
            t0 = time.perf_counter()
            async with self._uow() as uow:
                updates, step = await fn(state, uow)
                merged: AgentState = {**state, **updates}  # type: ignore[typeddict-item]
                duration_ms = (time.perf_counter() - t0) * 1000
                await uow.executions.add_step(
                    execution_id=state["execution_id"],
                    node=name,
                    status=step.status,
                    summary=step.summary,
                    detail=redact(step.detail),
                    started_at=started_at,
                    duration_ms=duration_ms,
                )
                await self._save(uow, merged)
            log.info(
                "agent.node",
                execution_id=state["execution_id"],
                node=name,
                step_status=step.status,
                execution_status=merged.get("status"),
                duration_ms=round(duration_ms, 2),
            )
            return updates

        node.__name__ = name
        return node

    async def _save(self, uow: UnitOfWork, state: AgentState) -> None:
        row = await uow.executions.get(state["execution_id"])
        if row is None:  # pragma: no cover - execution rows are never deleted mid-run
            raise RuntimeError("execution disappeared")
        c = state["counters"]
        now = self._clock.now()
        row.state = dict(state)
        row.status = state["status"]
        row.plan = state.get("plan")
        row.stop_reason = state.get("stop_reason")
        row.error = state.get("error")
        row.final_response = state.get("final_response")
        row.iterations = c["iterations"]
        row.llm_calls = c["llm_calls"]
        row.tool_calls = c["tool_calls"]
        row.prompt_tokens = c["prompt_tokens"]
        row.completion_tokens = c["completion_tokens"]
        row.estimated_cost_usd = c["cost_usd"]
        row.llm_latency_ms = c["llm_ms"]
        row.tool_latency_ms = c["tool_ms"]
        row.updated_at = now
        if ExecutionStatus(state["status"]).is_terminal:
            row.finished_at = now
            row.duration_ms = (now - row.created_at).total_seconds() * 1000

    async def run(self, state: AgentState, *, recursion_limit: int) -> AgentState:
        result: AgentState = await self.graph.ainvoke(
            state, config={"recursion_limit": recursion_limit}
        )
        return result
