"""Scripted provider: replays a fixed list of responses. Used by tests and evaluations to
put the engine in exact situations (malformed JSON, wrong tool, injected instructions)."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from typing import Any

from app.llm.base import LLMResponse, LLMToolCall, Message, ResponseSchema

Step = LLMResponse | Callable[[list[Message]], LLMResponse]
_ids = itertools.count(1)


def tool_call(name: str, args: dict[str, Any] | str, call_id: str | None = None) -> LLMToolCall:
    raw = args if isinstance(args, str) else json.dumps(args)
    return LLMToolCall(id=call_id or f"call_{next(_ids)}", name=name, arguments=raw)


def calls(*items: LLMToolCall) -> LLMResponse:
    return LLMResponse(content=None, tool_calls=list(items), model="scripted", prompt_tokens=10)


def text(content: str) -> LLMResponse:
    return LLMResponse(content=content, model="scripted", prompt_tokens=10, completion_tokens=5)


class ScriptedLLMProvider:
    name = "scripted"

    def __init__(
        self,
        plan: dict[str, Any] | str | list[dict[str, Any] | str] | None,
        steps: list[Step],
        *,
        repeat_last: bool = False,
    ) -> None:
        """`plan` may be a list: successive planning calls get successive items (the last
        one repeats). With repeat_last, the last step is replayed forever (limit tests)."""
        self.model = "scripted"
        self._plans = plan if isinstance(plan, list) else [plan]
        self._repeat_last = repeat_last
        self._steps = list(steps)
        self.requests: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[Message],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_schema: ResponseSchema | None = None,
    ) -> LLMResponse:
        self.requests.append({"messages": messages, "tools": tools, "schema": response_schema})
        if response_schema is not None:
            plan = self._plans.pop(0) if len(self._plans) > 1 else self._plans[0]
            raw = plan if isinstance(plan, str) else json.dumps(plan)
            return LLMResponse(content=raw, model="scripted", prompt_tokens=10)
        if not self._steps:
            return text("No further actions.")
        step = (
            self._steps[0] if (self._repeat_last and len(self._steps) == 1) else self._steps.pop(0)
        )
        return step(messages) if callable(step) else step
