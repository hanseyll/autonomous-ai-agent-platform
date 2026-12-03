"""Instrumented access to an LLMProvider: timing, tokens, cost, metrics, logs, timeout."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.agents.state import Counters
from app.core.logging import get_logger
from app.domain.errors import AgentPlatformError, LLMUnavailable
from app.llm.base import LLMProvider, LLMResponse, Message, ResponseSchema, estimate_cost_usd
from app.observability import metrics

log = get_logger(__name__)


class LLMGateway:
    def __init__(
        self,
        provider: LLMProvider,
        *,
        timeout_s: float,
        pricing_overrides: dict[str, dict[str, float]] | None = None,
    ) -> None:
        self.provider = provider
        self._timeout = timeout_s
        self._pricing = pricing_overrides or {}

    async def call(
        self,
        *,
        purpose: str,
        execution_id: str,
        counters: Counters,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        response_schema: ResponseSchema | None = None,
    ) -> LLMResponse:
        started = time.perf_counter()
        outcome = "ok"
        try:
            response = await asyncio.wait_for(
                self.provider.chat(messages, tools=tools, response_schema=response_schema),
                timeout=self._timeout,
            )
        except TimeoutError:
            outcome = "timeout"
            raise LLMUnavailable(f"LLM call timed out after {self._timeout}s") from None
        except AgentPlatformError:
            outcome = "error"
            raise
        except Exception as exc:
            outcome = "error"
            raise LLMUnavailable("LLM call failed", details={"type": type(exc).__name__}) from None
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            counters["llm_calls"] += 1
            counters["llm_ms"] += elapsed_ms
            metrics.LLM_LATENCY.labels(purpose=purpose).observe(elapsed_ms / 1000)
            metrics.LLM_CALLS.labels(
                provider=self.provider.name,
                model=self.provider.model,
                purpose=purpose,
                outcome=outcome,
            ).inc()
        model = response.model or self.provider.model
        cost = estimate_cost_usd(
            model, response.prompt_tokens, response.completion_tokens, self._pricing
        )
        counters["prompt_tokens"] += response.prompt_tokens
        counters["completion_tokens"] += response.completion_tokens
        counters["cost_usd"] = round(counters["cost_usd"] + cost, 8)
        metrics.LLM_TOKENS.labels(model=model, kind="prompt").inc(response.prompt_tokens)
        metrics.LLM_TOKENS.labels(model=model, kind="completion").inc(response.completion_tokens)
        metrics.LLM_COST.labels(model=model).inc(cost)
        log.info(
            "llm.call",
            execution_id=execution_id,
            purpose=purpose,
            provider=self.provider.name,
            model=model,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            estimated_cost_usd=cost,
            latency_ms=round(elapsed_ms, 2),
            tool_calls=[c.name for c in response.tool_calls],
            finish_reason=response.finish_reason,
        )
        return response
