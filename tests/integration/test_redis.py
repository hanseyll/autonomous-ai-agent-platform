"""Coordinator adapters: fakeredis always, real Redis when TEST_REDIS_URL is set."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import fakeredis
import pytest

from app.domain.errors import Conflict
from app.infrastructure.redis.coordination import (
    Coordinator,
    InMemoryCoordinator,
    RedisCoordinator,
)


@pytest.fixture(params=["memory", "fakeredis", "redis"])
async def coordinator(request: pytest.FixtureRequest) -> AsyncIterator[Coordinator]:
    if request.param == "memory":
        c: Coordinator = InMemoryCoordinator()
    elif request.param == "fakeredis":
        c = RedisCoordinator(fakeredis.FakeAsyncRedis(decode_responses=True))
    else:
        url = os.getenv("TEST_REDIS_URL")
        if not url:
            pytest.skip("TEST_REDIS_URL not set")
        c = RedisCoordinator.from_url(url)
        await c._r.flushdb()  # type: ignore[attr-defined]
    yield c
    await c.close()


async def test_lock_is_exclusive_and_released(coordinator: Coordinator) -> None:
    async with coordinator.lock("execution:1"):
        with pytest.raises(Conflict):
            async with coordinator.lock("execution:1"):
                pass
        async with coordinator.lock("execution:2"):
            pass
    async with coordinator.lock("execution:1"):  # released after the block
        pass


async def test_rate_limit(coordinator: Coordinator) -> None:
    results = [await coordinator.hit_rate_limit("user:a", limit=3, window_s=60) for _ in range(5)]
    assert results == [False, False, False, True, True]
    assert await coordinator.hit_rate_limit("user:b", limit=3, window_s=60) is False
    assert await coordinator.ping()
