"""Shared fixtures. No network, no credentials: SQLite files in tmp dirs, fake/in-process
Redis, and the deterministic mock or scripted model. Real Postgres/Redis tests run only
when TEST_DATABASE_URL / TEST_REDIS_URL are set."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.container import Container, build_container
from app.core.clock import FixedClock
from app.core.config import Settings
from app.core.security import Principal
from app.evaluations.harness import EVAL_NOW
from app.infrastructure.database.models import Base
from app.infrastructure.database.seed import seed_demo_data
from app.llm.base import LLMProvider
from app.main import create_app

OPERATOR_KEY = "op-key-0123456789abcdef"
APPROVER_KEY = "ap-key-0123456789abcdef"
VIEWER_KEY = "vw-key-0123456789abcdef"
ADMIN_KEY = "ad-key-0123456789abcdef"
API_KEYS = (
    f"olivia:operator:{OPERATOR_KEY},"
    f"arjun:approver:{APPROVER_KEY},"
    f"vera:viewer:{VIEWER_KEY},"
    f"ada:admin:{ADMIN_KEY}"
)


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(EVAL_NOW)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}",
        "execution_mode": "inline",
        "redis_url": "",
        "api_keys": API_KEYS,
        "allow_self_approval": False,
        "log_level": "WARNING",
        "app_env": "test",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


async def make_container(
    settings: Settings, clock: FixedClock, llm: LLMProvider | None = None
) -> Container:
    c = build_container(settings, clock=clock, llm=llm)
    async with c.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with c.uow_factory() as uow:
        await seed_demo_data(uow.session, clock)
    return c


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
async def container(settings: Settings, clock: FixedClock) -> AsyncIterator[Container]:
    c = await make_container(settings, clock)
    yield c
    await c.close()


@pytest.fixture
def operator() -> Principal:
    return Principal.from_roles("olivia", ("operator",))


@pytest.fixture
def approver() -> Principal:
    return Principal.from_roles("arjun", ("approver",))


@pytest.fixture
async def client(container: Container) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(container=container)
    app.state.container = container  # ASGITransport does not run the lifespan
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


requires_postgres = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set"
)
requires_redis = pytest.mark.skipif(
    not os.getenv("TEST_REDIS_URL"), reason="TEST_REDIS_URL not set"
)
