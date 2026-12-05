"""The guarded path from 'the model proposed a call' to 'a handler ran'.

    parse -> validate name -> validate arguments -> authorize -> loop/rejection check
          -> (approval, enforced by the graph) -> consume approval -> execute with timeout
          -> retry only if idempotent and the error is transient -> record

Nothing reaches a handler without passing every step; the model has no other way in.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import DBAPIError, OperationalError

from app.core.clock import Clock
from app.core.logging import get_logger, redact
from app.core.security import Principal
from app.domain import rules
from app.domain.agent import ToolCallRequest, ToolError, ToolExecutionResult
from app.domain.enums import ActionStatus, ErrorCategory, TicketCategory
from app.domain.errors import AgentPlatformError, Conflict
from app.infrastructure.database.models import ToolExecutionRow
from app.infrastructure.repositories.uow import UnitOfWorkFactory
from app.llm.base import LLMToolCall
from app.observability import metrics
from app.tools.registry import ToolContext, ToolRegistry, ToolSpec

log = get_logger(__name__)


@dataclass(frozen=True)
class ValidatedAction:
    call: ToolCallRequest
    spec: ToolSpec
    arguments: dict[str, Any]  # normalized by the input schema (defaults filled in)
    fingerprint: str


class ActionInvalid(Exception):
    def __init__(self, error: ToolError, *, fatal: bool = False) -> None:
        super().__init__(error.message)
        self.error = error
        self.fatal = fatal


def parse_tool_call(call: LLMToolCall) -> ToolCallRequest:
    """Never raises: malformed argument JSON becomes `arguments_error`."""
    try:
        parsed = json.loads(call.arguments) if call.arguments.strip() else {}
    except (ValueError, TypeError) as exc:
        return ToolCallRequest(
            call_id=call.id, tool=call.name[:128], arguments_error=f"invalid JSON: {exc}"[:300]
        )
    if not isinstance(parsed, dict):
        return ToolCallRequest(
            call_id=call.id, tool=call.name[:128], arguments_error="arguments must be an object"
        )
    return ToolCallRequest(call_id=call.id, tool=call.name[:128], arguments=parsed)


def classify(exc: BaseException) -> ToolError:
    if isinstance(exc, AgentPlatformError):
        return ToolError(
            category=exc.category, message=exc.message[:500], retryable=exc.category.retryable
        )
    if isinstance(exc, ValidationError):
        return ToolError(category=ErrorCategory.VALIDATION, message=_short_errors(exc))
    if isinstance(exc, TimeoutError):
        return ToolError(category=ErrorCategory.TIMEOUT, message="tool timed out", retryable=True)
    if isinstance(exc, OperationalError | DBAPIError):
        return ToolError(
            category=ErrorCategory.TRANSIENT, message="data store unavailable", retryable=True
        )
    if isinstance(exc, asyncio.CancelledError):
        return ToolError(category=ErrorCategory.CANCELLED, message="cancelled")
    # Unknown failure: the model gets a generic message, the log gets the type.
    return ToolError(category=ErrorCategory.INTERNAL, message="internal tool error")


def _short_errors(exc: ValidationError) -> str:
    parts = [
        f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()[:5]
    ]
    return "; ".join(parts)[:500]


class ToolExecutor:
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        max_retries: int = 2,
        loop_max_repeats: int = 2,
        delay_threshold_days: int = 5,
        retry_backoff_s: float = 0.05,
    ) -> None:
        self.registry = registry
        self._uow = uow_factory
        self._clock = clock
        self._max_retries = max_retries
        self._loop_max = loop_max_repeats
        self._threshold = delay_threshold_days
        self._backoff = retry_backoff_s

    # ------------------------------------------------------------------ validation
    def validate(
        self,
        call: ToolCallRequest,
        *,
        principal: Principal,
        signatures: dict[str, int],
        rejected_fingerprints: list[str],
        delay_evidence: frozenset[tuple[str, str]] | None = None,
    ) -> ValidatedAction:
        """`delay_evidence`: (customer_id, order_id) pairs that identify_delayed_orders reported
        earlier in this execution. When given, a DELAYED_ORDER ticket for any other order is
        refused here, before approval, so the model cannot decide delays on its own."""
        if call.arguments_error:
            raise ActionInvalid(
                ToolError(category=ErrorCategory.LLM_OUTPUT, message=call.arguments_error)
            )
        if not self.registry.has(call.tool):
            raise ActionInvalid(
                ToolError(
                    category=ErrorCategory.VALIDATION,
                    message=f"unknown tool '{call.tool}'. Available: {self.registry.names()}",
                )
            )
        try:
            spec = self.registry.get(call.tool)
        except AgentPlatformError as exc:  # disabled / unavailable
            raise ActionInvalid(classify(exc)) from None
        try:
            model: BaseModel = spec.input_model.model_validate(call.arguments)
        except ValidationError as exc:
            raise ActionInvalid(
                ToolError(category=ErrorCategory.VALIDATION, message=_short_errors(exc))
            ) from None
        missing = sorted(p for p in spec.permissions if not principal.has(p))
        if missing:
            raise ActionInvalid(
                ToolError(
                    category=ErrorCategory.AUTHORIZATION,
                    message=f"principal '{principal.subject}' lacks permission(s) {missing} "
                    f"required by '{spec.name}'",
                )
            )
        arguments = model.model_dump(mode="json")
        if (
            delay_evidence is not None
            and spec.name == "create_support_ticket"
            and arguments.get("category") == TicketCategory.DELAYED_ORDER.value
            and (arguments["customer_id"], arguments["order_id"]) not in delay_evidence
        ):
            raise ActionInvalid(
                ToolError(
                    category=ErrorCategory.VALIDATION,
                    message=f"a DELAYED_ORDER ticket needs identify_delayed_orders to report "
                    f"{arguments['order_id']} for customer {arguments['customer_id']} earlier "
                    "in this execution; it has not",
                )
            )
        fingerprint = rules.action_fingerprint(spec.name, arguments)
        if fingerprint in rejected_fingerprints:
            raise ActionInvalid(
                ToolError(
                    category=ErrorCategory.AUTHORIZATION,
                    message="this exact action was rejected by a human reviewer; not retrying",
                )
            )
        if signatures.get(fingerprint, 0) >= self._loop_max:
            raise ActionInvalid(
                ToolError(
                    category=ErrorCategory.LOOP_DETECTED,
                    message=f"'{spec.name}' proposed with identical arguments "
                    f"{signatures[fingerprint] + 1} times",
                ),
                fatal=True,
            )
        return ValidatedAction(call=call, spec=spec, arguments=arguments, fingerprint=fingerprint)

    # ------------------------------------------------------------------- execution
    async def execute(
        self,
        action: ValidatedAction,
        *,
        execution_id: str,
        principal: Principal,
        approval_id: str | None,
        may_create: bool = True,
    ) -> ToolExecutionResult:
        spec = action.spec
        key = rules.tool_idempotency_key(execution_id, spec.name, action.arguments)
        started = time.perf_counter()

        # Phase 1 (own transaction, committed before the handler runs): idempotency check,
        # approval consumption, and the "executing" record. A crash after this point can
        # never cause the same approval to be used twice.
        async with self._uow() as uow:
            existing = await uow.executions.tool_execution_by_key(key)
            if existing is not None and existing.status == ActionStatus.SUCCEEDED.value:
                return ToolExecutionResult(
                    call_id=action.call.call_id,
                    tool=spec.name,
                    status=ActionStatus.SUCCEEDED,
                    output=existing.output,
                    attempts=0,
                    duration_ms=0.0,
                    idempotency_key=key,
                    reused_previous_result=True,
                )
            if existing is not None and not spec.idempotent:
                return self._failed(
                    action,
                    key,
                    started,
                    0,
                    ToolError(
                        category=ErrorCategory.CONFLICT,
                        message="non-idempotent action was already attempted; not repeating it",
                    ),
                )
            if approval_id is not None:
                consumed = await uow.approvals.consume(
                    approval_id, fingerprint=action.fingerprint, now=self._clock.now()
                )
                if not consumed:
                    raise Conflict(
                        "approval is not in APPROVED state for this exact action "
                        "(already used, rejected, expired or arguments changed)"
                    )
            if existing is None:
                row = ToolExecutionRow(
                    execution_id=execution_id,
                    call_id=action.call.call_id,
                    tool=spec.name,
                    arguments=redact(action.arguments),
                    idempotency_key=key,
                    risk_level=spec.risk_level.value,
                    approval_id=approval_id,
                    status=ActionStatus.EXECUTED.value,
                    started_at=self._clock.now(),
                )
                await uow.executions.add_tool_execution(row)
            else:
                existing.status = ActionStatus.EXECUTED.value
                existing.call_id = action.call.call_id

        # Phase 2: run the handler. Each attempt is its own transaction, so a failed
        # attempt leaves no partial writes behind.
        attempts = 0
        max_attempts = 1 + (self._max_retries if spec.idempotent else 0)
        error: ToolError | None = None
        output: dict[str, Any] | None = None
        while attempts < max_attempts:
            attempts += 1
            try:
                async with self._uow() as uow:
                    ctx = ToolContext(
                        execution_id=execution_id,
                        principal=principal,
                        clock=self._clock,
                        orders=uow.orders,
                        tickets=uow.tickets,
                        audit=uow.audit,
                        idempotency_key=key,
                        delay_threshold_days=self._threshold,
                        may_create=may_create,
                    )
                    validated = spec.input_model.model_validate(action.arguments)
                    result = await asyncio.wait_for(
                        spec.handler(validated, ctx), timeout=spec.timeout_s
                    )
                    output = spec.output_model.model_validate(result).model_dump(mode="json")
                error = None
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = classify(exc)
                log.warning(
                    "tool.attempt_failed",
                    execution_id=execution_id,
                    tool=spec.name,
                    attempt=attempts,
                    category=error.category.value,
                    error_type=type(exc).__name__,
                )
                if not (spec.idempotent and error.retryable) or attempts >= max_attempts:
                    if error.category == ErrorCategory.TIMEOUT and not spec.idempotent:
                        error = ToolError(
                            category=ErrorCategory.TIMEOUT,
                            message="timed out; outcome unknown and the action is not "
                            "idempotent, so it was not retried",
                        )
                    break
                await asyncio.sleep(self._backoff * (2 ** (attempts - 1)))

        duration_ms = (time.perf_counter() - started) * 1000
        status = ActionStatus.SUCCEEDED if error is None else ActionStatus.FAILED
        async with self._uow() as uow:
            row2 = await uow.executions.tool_execution_by_key(key)
            if row2 is not None:
                row2.status = status.value
                row2.output = redact(output) if output is not None else None
                row2.error = error.model_dump(mode="json") if error else None
                row2.attempts = attempts
                row2.duration_ms = duration_ms
                row2.finished_at = self._clock.now()
            if spec.side_effects:
                await uow.audit.append(
                    actor=f"agent:{principal.subject}",
                    action=f"tool.{spec.name}",
                    resource_type="tool_execution",
                    resource_id=key[:16],
                    outcome=status.value.lower(),
                    execution_id=execution_id,
                    details={"approval_id": approval_id, "attempts": attempts},
                )
        metrics.TOOL_CALLS.labels(tool=spec.name, status=status.value).inc()
        metrics.TOOL_LATENCY.labels(tool=spec.name).observe(duration_ms / 1000)
        log.info(
            "tool.call",
            execution_id=execution_id,
            tool=spec.name,
            status=status.value,
            risk=spec.risk_level.value,
            approval_id=approval_id,
            attempts=attempts,
            duration_ms=round(duration_ms, 2),
            argument_keys=sorted(action.arguments),
            output_bytes=len(json.dumps(output, default=str)) if output else 0,
            error_category=error.category.value if error else None,
        )
        return ToolExecutionResult(
            call_id=action.call.call_id,
            tool=spec.name,
            status=status,
            output=output,
            error=error,
            attempts=attempts,
            duration_ms=duration_ms,
            idempotency_key=key,
        )

    def _failed(
        self,
        action: ValidatedAction,
        key: str,
        started: float,
        attempts: int,
        error: ToolError,
    ) -> ToolExecutionResult:
        return ToolExecutionResult(
            call_id=action.call.call_id,
            tool=action.spec.name,
            status=ActionStatus.FAILED,
            error=error,
            attempts=attempts,
            duration_ms=(time.perf_counter() - started) * 1000,
            idempotency_key=key,
        )
