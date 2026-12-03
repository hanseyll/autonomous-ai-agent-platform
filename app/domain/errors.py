"""Domain and application errors. Each carries an ErrorCategory used for retry decisions."""

from __future__ import annotations

from typing import Any

from app.domain.enums import ErrorCategory


class AgentPlatformError(Exception):
    category: ErrorCategory = ErrorCategory.INTERNAL
    http_status: int = 500
    code: str = "internal_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ValidationFailed(AgentPlatformError):
    category = ErrorCategory.VALIDATION
    http_status = 422
    code = "validation_error"


class NotFound(AgentPlatformError):
    category = ErrorCategory.NOT_FOUND
    http_status = 404
    code = "not_found"


class Forbidden(AgentPlatformError):
    category = ErrorCategory.AUTHORIZATION
    http_status = 403
    code = "forbidden"


class Unauthenticated(AgentPlatformError):
    category = ErrorCategory.AUTHORIZATION
    http_status = 401
    code = "unauthenticated"


class Conflict(AgentPlatformError):
    category = ErrorCategory.CONFLICT
    http_status = 409
    code = "conflict"


class RateLimited(AgentPlatformError):
    category = ErrorCategory.LIMIT_EXCEEDED
    http_status = 429
    code = "rate_limited"


class ToolUnavailable(AgentPlatformError):
    category = ErrorCategory.UNAVAILABLE
    http_status = 503
    code = "tool_unavailable"


class TransientToolError(AgentPlatformError):
    category = ErrorCategory.TRANSIENT
    http_status = 503
    code = "transient_error"


class LLMOutputError(AgentPlatformError):
    """The model returned something unusable (invalid JSON, missing fields, bad values)."""

    category = ErrorCategory.LLM_OUTPUT
    http_status = 502
    code = "llm_output_error"


class LLMUnavailable(AgentPlatformError):
    category = ErrorCategory.UNAVAILABLE
    http_status = 503
    code = "llm_unavailable"
