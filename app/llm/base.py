"""Provider-neutral LLM port. The engine depends on this, never on an SDK."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

Message = dict[str, Any]


@dataclass(frozen=True)
class LLMToolCall:
    id: str
    name: str
    arguments: str  # raw JSON text exactly as the model produced it


@dataclass(frozen=True)
class LLMResponse:
    content: str | None
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    finish_reason: str | None = None


@dataclass(frozen=True)
class ResponseSchema:
    name: str
    schema: dict[str, Any]


class LLMProvider(Protocol):
    name: str
    model: str

    async def chat(
        self,
        messages: list[Message],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_schema: ResponseSchema | None = None,
    ) -> LLMResponse: ...


DEFAULT_PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    # Public list prices at the time of writing; override with LLM_PRICING_OVERRIDES.
    "gpt-4.1-mini": {"input": 0.40, "output": 1.60},
    "gpt-4.1": {"input": 2.00, "output": 8.00},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "mock-operations-model": {"input": 0.0, "output": 0.0},
}


_SNAPSHOT_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    overrides: dict[str, dict[str, float]] | None = None,
) -> float:
    table = {**DEFAULT_PRICING_USD_PER_1M, **(overrides or {})}
    # Providers report dated snapshots ("gpt-4.1-mini-2025-04-14"); price them as the base model.
    price = table.get(model) or table.get(_SNAPSHOT_SUFFIX.sub("", model))
    if price is None:
        return 0.0  # unknown model: reported as 0 and flagged by `cost_known` in metrics
    return round(
        (prompt_tokens * price["input"] + completion_tokens * price["output"]) / 1_000_000, 8
    )
