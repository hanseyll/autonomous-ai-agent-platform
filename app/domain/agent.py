"""Structured contracts between the LLM, the execution engine and the API.

Anything the model produces is parsed into one of these models before the engine uses
it; anything that fails to parse is an LLMOutputError, never a silent default.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.enums import (
    ActionStatus,
    ApprovalStatus,
    ErrorCategory,
    ExecutionStatus,
    RiskLevel,
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- planning
class PlannedAction(_Strict):
    step: int = Field(ge=1, le=50, description="1-based position in the plan")
    tool: str = Field(min_length=1, max_length=64, description="Registered tool name")
    purpose: str = Field(min_length=1, max_length=300)
    depends_on: list[int] = Field(
        default_factory=list, description="Earlier step numbers whose output this step needs"
    )
    repeat_for_each: bool = Field(
        default=False,
        description="True when the step runs once per item produced by a previous step",
    )


class AgentExecutionPlan(_Strict):
    goal: str = Field(min_length=1, max_length=500)
    customer_id: str | None = Field(default=None, max_length=32)
    actions: list[PlannedAction] = Field(min_length=1, max_length=20)
    success_criteria: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def _consistent(self) -> AgentExecutionPlan:
        steps = [a.step for a in self.actions]
        if steps != list(range(1, len(steps) + 1)):
            raise ValueError(f"plan steps must be numbered 1..n in order, got {steps}")
        for action in self.actions:
            for dep in action.depends_on:
                if dep >= action.step:
                    raise ValueError(
                        f"step {action.step} depends on step {dep}, which is not earlier"
                    )
        return self


# ------------------------------------------------------------------------ tool calling
class ToolCallRequest(_Strict):
    """One tool call proposed by the model, after JSON parsing (not yet validated)."""

    call_id: str = Field(min_length=1, max_length=128)
    tool: str = Field(max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Set when the model's argument string was not a JSON object.
    arguments_error: str | None = None


class ToolError(_Strict):
    category: ErrorCategory
    message: str
    retryable: bool = False


class ToolExecutionResult(_Strict):
    call_id: str
    tool: str
    status: Literal[ActionStatus.SUCCEEDED, ActionStatus.FAILED]
    output: dict[str, Any] | None = None
    error: ToolError | None = None
    attempts: int = Field(ge=0)
    duration_ms: float = Field(ge=0)
    idempotency_key: str
    reused_previous_result: bool = False


# ---------------------------------------------------------------------------- approval
class ApprovalRequest(_Strict):
    id: str
    execution_id: str
    call_id: str
    tool: str
    arguments: dict[str, Any]
    risk_level: RiskLevel
    reason: str
    status: ApprovalStatus
    requested_by: str
    requested_at: datetime
    expires_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_comment: str | None = None


# ----------------------------------------------------------------------------- results
class ActionRecord(_Strict):
    """What happened to one proposed action. Built from the trace, never by the model."""

    call_id: str
    tool: str
    arguments: dict[str, Any]
    status: ActionStatus
    risk_level: RiskLevel | None = None
    approval_id: str | None = None
    error: ToolError | None = None
    output: dict[str, Any] | None = None
    verified: bool | None = None  # post-condition checked against the system of record


class ExecutionSummary(_Strict):
    status: ExecutionStatus
    stop_reason: str
    iterations: int
    llm_calls: int
    tool_calls: int
    actions_succeeded: int
    actions_failed: int
    actions_rejected: int
    actions_invalid: int
    orders_retrieved: int
    delayed_order_ids: list[str]
    tickets_created: list[str]
    tickets_already_open: list[str]
    tickets_verified: list[str]
    notifications_sent: int
    prompt_tokens: int
    completion_tokens: int
    estimated_cost_usd: float
    duration_ms: float


class AgentFinalResponse(_Strict):
    execution_id: str
    status: ExecutionStatus
    outcome: Literal["completed", "partial", "failed", "cancelled"]
    summary: str = Field(description="Deterministic report generated from the execution trace")
    model_summary: str | None = Field(
        default=None, description="The model's own closing text; informational, not verified"
    )
    actions: list[ActionRecord]
    data: ExecutionSummary
    warnings: list[str] = Field(default_factory=list)
