from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.container import Container, build_container
from app.core.clock import FixedClock
from app.infrastructure.database.models import Base
from app.infrastructure.database.seed import seed_demo_data
from tests.conftest import make_settings


@pytest.fixture(params=["sqlite", "postgres"])
async def db(
    request: pytest.FixtureRequest, tmp_path: Path, clock: FixedClock
) -> AsyncIterator[Container]:
    """The same repository tests run on SQLite always and on PostgreSQL when available."""
    if request.param == "postgres":
        url = os.getenv("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set")
        settings = make_settings(tmp_path, database_url=url)
    else:
        settings = make_settings(tmp_path)
    c = build_container(settings, clock=clock)
    async with c.engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with c.uow_factory() as uow:
        await seed_demo_data(uow.session, clock)
    yield c
    await c.close()
