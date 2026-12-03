"""When does an action need a human? Decided in code from the tool's metadata."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.enums import RiskLevel
from app.tools.registry import ToolSpec


@dataclass(frozen=True)
class ApprovalDecision:
    required: bool
    reason: str


def approval_policy(
    spec: ToolSpec, *, min_risk: RiskLevel, planned_tools: list[str]
) -> ApprovalDecision:
    if spec.risk_level.at_least(min_risk):
        return ApprovalDecision(
            True, f"{spec.risk_level.value} risk tool (threshold {min_risk.value})"
        )
    if spec.side_effects and spec.name not in planned_tools:
        return ApprovalDecision(True, "side-effecting action that was not in the plan")
    return ApprovalDecision(False, f"{spec.risk_level.value} risk, below approval threshold")
