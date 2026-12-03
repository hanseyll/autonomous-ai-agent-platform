"""Prometheus metrics (scraped at /metrics). Labels are low-cardinality by design:
no execution ids, customer ids or arguments."""

from __future__ import annotations

from prometheus_client import Counter, Histogram

_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)

EXECUTIONS = Counter(
    "agent_executions_total", "Executions that reached a terminal status", ["status", "outcome"]
)
EXECUTION_DURATION = Histogram(
    "agent_execution_duration_seconds",
    "Wall-clock time of an execution segment (start or resume until stop/interrupt)",
    buckets=_LATENCY_BUCKETS,
)
EXECUTION_COST = Histogram(
    "agent_execution_cost_usd",
    "Estimated LLM cost per finished execution",
    buckets=(0, 0.0001, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1),
)
LLM_CALLS = Counter(
    "agent_llm_calls_total", "LLM calls", ["provider", "model", "purpose", "outcome"]
)
LLM_LATENCY = Histogram(
    "agent_llm_latency_seconds", "LLM call latency", ["purpose"], buckets=_LATENCY_BUCKETS
)
LLM_TOKENS = Counter("agent_llm_tokens_total", "LLM tokens", ["model", "kind"])
LLM_COST = Counter("agent_llm_cost_usd_total", "Estimated LLM cost in USD", ["model"])
TOOL_CALLS = Counter("agent_tool_calls_total", "Tool executions", ["tool", "status"])
TOOL_LATENCY = Histogram(
    "agent_tool_latency_seconds", "Tool execution latency", ["tool"], buckets=_LATENCY_BUCKETS
)
INVALID_ACTIONS = Counter(
    "agent_invalid_actions_total", "Proposed actions rejected by validation", ["category"]
)
APPROVALS = Counter("agent_approvals_total", "Approval requests and decisions", ["event"])
