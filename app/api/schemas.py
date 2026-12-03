"""HTTP request/response models (separate from domain models on purpose)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.domain.agent import ApprovalRequest


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


class ExecutionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instruction: str = Field(
        min_length=1,
        max_length=20000,
        examples=[
            "Check all pending orders for customer 1234, identify those delayed by more than five "
            "days, create a support ticket for each delayed order, and summarize the results."
        ],
    )


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: str | None = Field(
        default=None, description="Optional guard: must match the pending approval"
    )
    comment: str | None = Field(default=None, max_length=1000)


class ExecutionMetrics(BaseModel):
    iterations: int
    llm_calls: int
    tool_calls: int
    prompt_tokens: int
    completion_tokens: int
    estimated_cost_usd: float
    llm_latency_ms: float
    tool_latency_ms: float
    duration_ms: float


class ExecutionOut(BaseModel):
    id: str
    status: str
    instruction: str
    created_by: str
    llm_provider: str
    model: str
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    stop_reason: str | None
    error: dict[str, Any] | None
    plan: dict[str, Any] | None
    actions: list[dict[str, Any]]
    pending_approval: ApprovalRequest | None
    approvals: list[ApprovalRequest]
    final_response: dict[str, Any] | None
    warnings: list[str]
    metrics: ExecutionMetrics


class ExecutionListItem(BaseModel):
    id: str
    status: str
    instruction: str
    created_by: str
    created_at: datetime
    finished_at: datetime | None
    stop_reason: str | None
    outcome: str | None


class StepOut(BaseModel):
    sequence: int
    node: str
    status: str
    summary: str
    detail: dict[str, Any]
    started_at: datetime
    duration_ms: float


class Page[T](BaseModel):
    items: list[T]
    page: int
    page_size: int
    total: int


class ToolOut(BaseModel):
    name: str
    description: str
    risk_level: str
    permissions: list[str]
    timeout_s: float
    idempotent: bool
    side_effects: bool
    enabled: bool
    requires_approval: bool
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]


class HealthOut(BaseModel):
    status: str
    database: str
    redis: str
    llm_provider: str
    model: str
    version: str


class MetricsSummary(BaseModel):
    executions_total: int
    by_status: dict[str, int]
    finished: int
    task_success_rate: float | None = Field(
        description="COMPLETED with outcome 'completed' / finished executions"
    )
    avg_duration_ms: float | None
    avg_llm_calls: float | None
    avg_tool_calls: float | None
    avg_cost_usd: float | None
    total_cost_usd: float


class MemoryItem(BaseModel):
    key: str
    value: dict[str, Any]
    updated_at: str
