"""Long-term memory in PostgreSQL, with explicit rules.

STORE   Only deterministic facts produced by tools in a finished execution, keyed by
        scope ("customer:<id>") and key. Never the raw instruction, model text, order
        notes, e-mail addresses or other PII.
RETRIEVE At the start of an execution, active (non-expired) memories for the customer
        named in the instruction, passed to the model inside <memory> as untrusted data.
UPDATE  Upsert on (scope, key): a newer fact replaces the older one; expiry restarts.
DELETE  On request (DELETE /api/v1/memory/{scope}) and automatically after the
        retention period (MEMORY_RETENTION_DAYS, default 30) by `purge_expired`.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from app.core.clock import Clock
from app.infrastructure.repositories.uow import UnitOfWork

ALLOWED_KEYS = {"last_delay_check"}
MAX_VALUE_ITEMS = 50


def customer_scope(customer_id: str) -> str:
    return f"customer:{customer_id}"


class LongTermMemory:
    def __init__(self, clock: Clock, retention_days: int) -> None:
        self._clock = clock
        self._retention = timedelta(days=retention_days)

    async def retrieve(self, uow: UnitOfWork, scope: str) -> list[dict[str, Any]]:
        rows = await uow.memories.list_active(scope, self._clock.now())
        return [
            {"key": r.key, "value": r.value, "updated_at": r.updated_at.isoformat()} for r in rows
        ]

    async def store(
        self,
        uow: UnitOfWork,
        *,
        scope: str,
        key: str,
        value: dict[str, Any],
        source_execution_id: str,
    ) -> None:
        if key not in ALLOWED_KEYS:
            raise ValueError(f"memory key '{key}' is not allowed")
        for item in value.values():
            if isinstance(item, list) and len(item) > MAX_VALUE_ITEMS:
                raise ValueError("memory value too large")
        now = self._clock.now()
        await uow.memories.upsert(
            scope=scope,
            key=key,
            kind="fact",
            value=value,
            source_execution_id=source_execution_id,
            now=now,
            expires_at=now + self._retention,
        )

    async def delete_scope(self, uow: UnitOfWork, scope: str) -> int:
        return await uow.memories.delete_scope(scope)

    async def purge_expired(self, uow: UnitOfWork) -> int:
        return await uow.memories.purge_expired(self._clock.now())
