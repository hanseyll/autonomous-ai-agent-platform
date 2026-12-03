"""Deterministic offline stand-in for a tool-calling model.

It is a small rule-based policy, not a language model: it reads the instruction and the
tool results already in the conversation and proposes the next tool calls, exactly as a
real model would through the same message format. It lets the whole platform (API, graph,
approvals, persistence, UI) run without credentials. It is NOT evidence of how a real model
behaves; see docs/architecture/evaluation.md.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.llm.base import LLMResponse, LLMToolCall, Message, ResponseSchema

MOCK_MODEL = "mock-operations-model"
_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4,
    "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
}  # fmt: skip


@dataclass
class Intent:
    customer_id: str | None
    threshold_days: int
    pending_only: bool
    wants_delays: bool
    wants_tickets: bool
    wants_notification: bool
    order_ids: list[str] = field(default_factory=list)


def parse_intent(text: str, default_threshold: int = 5) -> Intent:
    lowered = text.lower()
    cust = re.search(r"(?:customer|cliente)\s*(?:id\s*)?[#:]?\s*([A-Za-z0-9_-]{1,32})", lowered)
    threshold = default_threshold
    days = re.search(r"(\d{1,3}|[a-z]+)\s*(?:days|días|dias)", lowered)
    if days:
        token = days.group(1)
        threshold = int(token) if token.isdigit() else _WORD_NUMBERS.get(token, default_threshold)
    return Intent(
        customer_id=cust.group(1) if cust else None,
        threshold_days=threshold,
        pending_only=bool(re.search(r"pending|pendiente", lowered)),
        wants_delays=bool(re.search(r"delay|late|retras|atrasad", lowered)),
        wants_tickets=bool(re.search(r"ticket", lowered)),
        wants_notification=bool(re.search(r"notif|notify|notifica|send .*message", lowered)),
        order_ids=re.findall(r"ord-\d{4,10}", lowered),
    )


def _estimate_tokens(payload: Any) -> int:
    return max(1, len(json.dumps(payload, default=str)) // 4)


class MockLLMProvider:
    name = "mock"

    def __init__(self, default_threshold: int = 5) -> None:
        self.model = MOCK_MODEL
        self._default_threshold = default_threshold
        self._counter = 0

    async def chat(
        self,
        messages: list[Message],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_schema: ResponseSchema | None = None,
    ) -> LLMResponse:
        instruction = _user_instruction(messages)
        intent = parse_intent(instruction, self._default_threshold)
        if response_schema is not None:
            content = json.dumps(self._plan(intent))
            return self._response(messages, content=content)
        calls = self._next_calls(intent, messages)
        if calls:
            return self._response(messages, tool_calls=calls)
        return self._response(messages, content=self._closing_text(messages))

    # ------------------------------------------------------------------ planning
    def _plan(self, intent: Intent) -> dict[str, Any]:
        actions: list[dict[str, Any]] = []

        def add(tool: str, purpose: str, deps: list[int], each: bool = False) -> None:
            actions.append(
                {
                    "step": len(actions) + 1,
                    "tool": tool,
                    "purpose": purpose,
                    "depends_on": deps,
                    "repeat_for_each": each,
                }
            )

        if intent.customer_id:
            add("get_customer_orders", "Retrieve the customer's orders", [])
            if intent.wants_delays or intent.wants_tickets:
                add("identify_delayed_orders", "Find orders over the delay threshold", [1])
            if intent.wants_tickets:
                add("create_support_ticket", "Open one ticket per delayed order", [2], True)
                add("get_ticket_status", "Verify each ticket exists", [3], True)
            if intent.wants_notification:
                add("send_notification", "Notify the customer", [len(actions)])
        elif intent.order_ids:
            add("get_order_details", "Look up the referenced orders", [], True)
        else:
            add("get_customer_orders", "Cannot proceed without a customer id", [])
        return {
            "goal": "Handle the operations request for customer "
            + (intent.customer_id or "unknown"),
            "customer_id": intent.customer_id,
            "actions": actions,
            "success_criteria": ["Every reported fact comes from a tool result"],
        }

    # ------------------------------------------------------------------- acting
    def _next_calls(self, intent: Intent, messages: list[Message]) -> list[LLMToolCall]:
        history = _tool_history(messages)
        if not intent.customer_id:
            for oid in intent.order_ids:
                if not history.called("get_order_details", order_id=oid.upper()):
                    return [self._call("get_order_details", {"order_id": oid.upper()})]
            return []
        cid = intent.customer_id
        status = "PENDING" if intent.pending_only else None
        if not history.called("get_customer_orders"):
            return [self._call("get_customer_orders", {"customer_id": cid, "status": status})]
        if (intent.wants_delays or intent.wants_tickets) and not history.called(
            "identify_delayed_orders"
        ):
            args = {"customer_id": cid, "threshold_days": intent.threshold_days, "status": status}
            return [self._call("identify_delayed_orders", args)]
        if intent.wants_tickets:
            delayed = history.last_output("identify_delayed_orders") or {}
            pending = [
                d["order_id"]
                for d in delayed.get("delayed_orders", [])
                if not history.called("create_support_ticket", order_id=d["order_id"])
            ]
            if pending:
                return [
                    self._call(
                        "create_support_ticket",
                        {
                            "customer_id": cid,
                            "order_id": oid,
                            "subject": f"Delayed order {oid}",
                            "description": (
                                f"Order {oid} is delayed by more than {intent.threshold_days} "
                                "days. Opened by the operations agent."
                            ),
                            "priority": "HIGH",
                            "category": "DELAYED_ORDER",
                        },
                    )
                    for oid in pending
                ]
            to_verify = [
                out["ticket_id"]
                for out in history.outputs("create_support_ticket")
                if not history.called("get_ticket_status", ticket_id=out["ticket_id"])
            ]
            if to_verify:
                return [self._call("get_ticket_status", {"ticket_id": t}) for t in to_verify]
        if intent.wants_notification and not history.called("send_notification"):
            message = "We are looking into the delay on your orders and will update you shortly."
            return [
                self._call(
                    "send_notification",
                    {"customer_id": cid, "channel": "EMAIL", "message": message},
                )
            ]
        return []

    def _closing_text(self, messages: list[Message]) -> str:
        history = _tool_history(messages)
        created = [o["ticket_id"] for o in history.outputs("create_support_ticket")]
        failed = history.failed_count()
        return (
            f"Finished. Tool calls: {history.count()}; tickets returned: {len(created)}; "
            f"failed or rejected calls: {failed}."
        )

    def _call(self, name: str, args: dict[str, Any]) -> LLMToolCall:
        self._counter += 1
        # Unique across processes: a resumed execution may be continued by a new instance.
        call_id = f"call_mock_{uuid.uuid4().hex[:12]}"
        return LLMToolCall(id=call_id, name=name, arguments=json.dumps(args))

    def _response(
        self,
        messages: list[Message],
        *,
        content: str | None = None,
        tool_calls: list[LLMToolCall] | None = None,
    ) -> LLMResponse:
        completion = content or json.dumps([c.arguments for c in tool_calls or []])
        return LLMResponse(
            content=content,
            tool_calls=tool_calls or [],
            model=self.model,
            prompt_tokens=_estimate_tokens(messages),
            completion_tokens=_estimate_tokens(completion),
            latency_ms=0.0,
            finish_reason="tool_calls" if tool_calls else "stop",
        )


# --------------------------------------------------------------------------- helpers
def _user_instruction(messages: list[Message]) -> str:
    for m in messages:
        if m.get("role") == "user":
            text = str(m.get("content", ""))
            match = re.search(r"<instruction>(.*?)</instruction>", text, re.S)
            return match.group(1) if match else text
    return ""


class _History:
    def __init__(self) -> None:
        self.calls: dict[str, tuple[str, dict[str, Any]]] = {}
        self.results: dict[str, dict[str, Any]] = {}

    def called(self, tool: str, **match: Any) -> bool:
        return any(
            name == tool and all(args.get(k) == v for k, v in match.items())
            for name, args in self.calls.values()
        )

    def outputs(self, tool: str) -> list[dict[str, Any]]:
        out = []
        for call_id, (name, _) in self.calls.items():
            result = self.results.get(call_id, {})
            if name == tool and result.get("status") == "SUCCEEDED":
                out.append(result.get("data") or {})
        return out

    def last_output(self, tool: str) -> dict[str, Any] | None:
        outs = self.outputs(tool)
        return outs[-1] if outs else None

    def count(self) -> int:
        return len(self.calls)

    def failed_count(self) -> int:
        return sum(1 for r in self.results.values() if r.get("status") != "SUCCEEDED")


def _tool_history(messages: list[Message]) -> _History:
    h = _History()
    for m in messages:
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except (ValueError, TypeError):
                    args = {}
                h.calls[tc["id"]] = (tc["function"]["name"], args if isinstance(args, dict) else {})
        elif m.get("role") == "tool":
            try:
                h.results[m["tool_call_id"]] = json.loads(m.get("content") or "{}")
            except (ValueError, TypeError):
                h.results[m["tool_call_id"]] = {"status": "UNKNOWN"}
    return h
