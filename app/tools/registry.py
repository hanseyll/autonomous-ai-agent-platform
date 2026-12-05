"""Tool registry: the only list of actions the agent can ever take.

A tool is data (name, description, schemas, permissions, risk, timeout, retry safety)
plus an async handler. The engine looks tools up by name here; an unknown name is a
validation error, so the model cannot invent capabilities.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic import BaseModel

from app.core.clock import Clock
from app.core.security import Principal
from app.domain.enums import RiskLevel
from app.domain.errors import ToolUnavailable, ValidationFailed
from app.domain.ports import AuditLog, OrderReader, TicketStore
from app.llm.json_schema import strict_schema


@dataclass(frozen=True)
class ToolContext:
    """Everything a handler may touch. Handlers get ports, not a raw DB session."""

    execution_id: str
    principal: Principal
    clock: Clock
    orders: OrderReader
    tickets: TicketStore
    audit: AuditLog
    idempotency_key: str
    delay_threshold_days: int = 5
    # False when the call skipped human approval because the outcome was "return the ticket
    # that is already open": a handler must then not create anything new.
    may_create: bool = True


Handler = Callable[[Any, ToolContext], Awaitable[BaseModel]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Handler
    permissions: frozenset[str]
    risk_level: RiskLevel
    timeout_s: float = 5.0
    # Safe to run again with the same arguments (reads, or writes guarded by a dedup key).
    idempotent: bool = True
    side_effects: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)

    def openai_definition(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": strict_schema(self.input_model),
                "strict": True,
            },
        }

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "risk_level": self.risk_level.value,
            "permissions": sorted(self.permissions),
            "timeout_s": self.timeout_s,
            "idempotent": self.idempotent,
            "side_effects": self.side_effects,
            "input_schema": self.input_model.model_json_schema(),
            "output_schema": self.output_model.model_json_schema(),
        }


class ToolRegistry:
    def __init__(self, disabled: set[str] | None = None) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._disabled = set(disabled or ())

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool '{spec.name}' is already registered")
        if not spec.name.replace("_", "").isalnum():
            raise ValueError(f"invalid tool name '{spec.name}'")
        self._tools[spec.name] = spec

    def replace(self, name: str, **changes: Any) -> None:
        """Override fields of a registered tool (used for configuration and fault tests)."""
        self._tools[name] = replace(self._tools[name], **changes)

    def disable(self, name: str) -> None:
        self._disabled.add(name)

    def has(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> ToolSpec:
        try:
            spec = self._tools[name]
        except KeyError:
            raise ValidationFailed(
                f"unknown tool '{name}'", details={"available": self.names()}
            ) from None
        if name in self._disabled:
            raise ToolUnavailable(f"tool '{name}' is currently unavailable")
        return spec

    def names(self) -> list[str]:
        return sorted(self._tools)

    def all(self) -> list[ToolSpec]:
        return [self._tools[n] for n in self.names()]

    def is_enabled(self, name: str) -> bool:
        return name in self._tools and name not in self._disabled

    def openai_tools(self) -> list[dict[str, Any]]:
        return [t.openai_definition() for t in self.all() if t.name not in self._disabled]
