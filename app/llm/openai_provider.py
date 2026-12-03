"""OpenAI Chat Completions adapter (function calling + strict structured outputs).

Retries: the SDK retries transport errors and 429/5xx (`max_retries`). LLM calls have
no side effects, so retrying them is always safe; tool calls are retried elsewhere and
only when the tool is idempotent.
"""

from __future__ import annotations

import time
from typing import Any

import openai
from openai import AsyncOpenAI

from app.domain.errors import LLMUnavailable
from app.llm.base import LLMResponse, LLMToolCall, Message, ResponseSchema


class OpenAIProvider:
    name = "openai"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str | None = None,
        timeout_s: float = 30.0,
        max_retries: int = 2,
        temperature: float = 0.0,
    ) -> None:
        self.model = model
        self._temperature = temperature
        self._client = AsyncOpenAI(
            api_key=api_key, base_url=base_url, timeout=timeout_s, max_retries=max_retries
        )

    async def chat(
        self,
        messages: list[Message],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_schema: ResponseSchema | None = None,
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self._temperature,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
            kwargs["parallel_tool_calls"] = True
        if response_schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": response_schema.name,
                    "schema": response_schema.schema,
                    "strict": True,
                },
            }
        started = time.perf_counter()
        try:
            completion = await self._client.chat.completions.create(**kwargs)
        except openai.APIStatusError as exc:
            # Never include the request (it may echo headers); status + type is enough.
            raise LLMUnavailable(
                f"OpenAI returned HTTP {exc.status_code}", details={"type": type(exc).__name__}
            ) from None
        except openai.OpenAIError as exc:
            raise LLMUnavailable(
                "OpenAI request failed", details={"type": type(exc).__name__}
            ) from None
        latency_ms = (time.perf_counter() - started) * 1000
        choice = completion.choices[0]
        calls = [
            LLMToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments or "")
            for tc in (choice.message.tool_calls or [])
            if getattr(tc, "function", None) is not None
        ]
        usage = completion.usage
        return LLMResponse(
            content=choice.message.content,
            tool_calls=calls,
            model=completion.model,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
            latency_ms=latency_ms,
            finish_reason=choice.finish_reason,
        )
