"""Cross-process coordination: rate limiting and per-execution locks.

`RedisCoordinator` is the production adapter. `InMemoryCoordinator` keeps the same
semantics inside one process, for local runs without Redis and for unit tests; it is
not safe with several API replicas (documented limitation).
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import WatchError

from app.domain.errors import Conflict


class Coordinator(Protocol):
    async def hit_rate_limit(self, key: str, *, limit: int, window_s: int) -> bool:
        """Count one hit; return True when the caller is over the limit."""
        ...

    def lock(self, name: str, *, ttl_s: int = 600) -> AbstractAsyncContextManager[None]: ...

    async def ping(self) -> bool: ...

    async def close(self) -> None: ...


class RedisCoordinator:
    def __init__(self, client: Redis) -> None:
        self._r = client

    @classmethod
    def from_url(cls, url: str) -> RedisCoordinator:
        return cls(Redis.from_url(url, decode_responses=True))

    async def hit_rate_limit(self, key: str, *, limit: int, window_s: int) -> bool:
        bucket = f"rl:{key}:{int(time.time() // window_s)}"
        pipe = self._r.pipeline()
        pipe.incr(bucket)
        pipe.expire(bucket, window_s * 2)
        count, _ = await pipe.execute()
        return int(count) > limit

    @asynccontextmanager
    async def lock(self, name: str, *, ttl_s: int = 600) -> AsyncIterator[None]:
        token = secrets.token_hex(16)
        key = f"lock:{name}"
        if not await self._r.set(key, token, nx=True, ex=ttl_s):
            raise Conflict(f"'{name}' is being processed by another request")
        try:
            yield
        finally:
            await self._release(key, token)

    async def _release(self, key: str, token: str) -> None:
        """Delete the lock only if we still own it (optimistic WATCH/MULTI, no Lua)."""
        async with self._r.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                if await pipe.get(key) == token:
                    pipe.multi()  # type: ignore[no-untyped-call]
                    pipe.delete(key)
                    await pipe.execute()
                else:
                    await pipe.unwatch()  # type: ignore[no-untyped-call]
            except WatchError:
                pass  # changed under us: it is no longer our lock

    async def ping(self) -> bool:
        try:
            return bool(await self._r.ping())
        except Exception:
            return False

    async def close(self) -> None:
        await self._r.aclose()


class InMemoryCoordinator:
    def __init__(self) -> None:
        self._hits: dict[str, int] = {}
        self._locks: set[str] = set()
        self._guard = asyncio.Lock()

    async def hit_rate_limit(self, key: str, *, limit: int, window_s: int) -> bool:
        bucket = f"{key}:{int(time.time() // window_s)}"
        async with self._guard:
            self._hits[bucket] = self._hits.get(bucket, 0) + 1
            return self._hits[bucket] > limit

    @asynccontextmanager
    async def lock(self, name: str, *, ttl_s: int = 600) -> AsyncIterator[None]:
        async with self._guard:
            if name in self._locks:
                raise Conflict(f"'{name}' is being processed by another request")
            self._locks.add(name)
        try:
            yield
        finally:
            self._locks.discard(name)

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None
