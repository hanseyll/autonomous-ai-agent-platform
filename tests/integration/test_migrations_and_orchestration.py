"""Alembic produces exactly the ORM schema; interrupted executions resume in a new process."""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from app.container import build_container
from app.core.clock import FixedClock
from app.core.security import Principal
from app.evaluations.scenarios import MAIN_INSTRUCTION
from app.infrastructure.database.models import Base
from tests.conftest import make_container, make_settings

ROOT = Path(__file__).resolve().parents[2]


def _alembic(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.cmd_opts = type("Opts", (), {"x": [f"url={url}"]})()  # type: ignore[assignment]
    cfg.attributes["configure_logger"] = False
    return cfg


async def test_migrations_match_models_and_downgrade(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'm.db').as_posix()}"
    cfg = _alembic(url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        diff = await conn.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    await engine.dispose()
    assert diff == [], diff
    await asyncio.to_thread(command.downgrade, cfg, "base")


async def test_graph_is_explicit(tmp_path: Path, clock: FixedClock) -> None:
    c = await make_container(make_settings(tmp_path), clock)
    mermaid = c.orchestrator.mermaid()
    for node in ("understand_request", "request_approval", "evaluate_result", "generate_response"):
        assert node in mermaid
    await c.close()


async def test_resume_after_process_restart(tmp_path: Path, clock: FixedClock) -> None:
    settings = make_settings(tmp_path, allow_self_approval=True)
    first = await make_container(settings, clock)
    p = Principal.from_roles("ana", ("operator", "approver"))
    eid = await first.service.create(instruction=MAIN_INSTRUCTION, principal=p)
    async with first.uow_factory() as uow:
        row = await uow.executions.get(eid)
        assert row is not None and row.status == "AWAITING_APPROVAL"
        steps_before = row.state["counters"]["llm_calls"]
    await first.close()  # the "process" dies while waiting for a human

    second = build_container(settings, clock=clock)  # fresh process, same database
    for _ in range(2):
        async with second.uow_factory() as uow:
            pending = await uow.approvals.pending_for_execution(eid)
        assert pending is not None
        await second.service.approve(eid, principal=p, approval_id=pending.id, comment=None)
    async with second.uow_factory() as uow:
        row = await uow.executions.get(eid)
        assert row is not None and row.status == "COMPLETED"
        assert row.state["counters"]["llm_calls"] > steps_before
        assert len(row.final_response["data"]["tickets_created"]) == 2  # type: ignore[index]
    await second.close()


async def test_recover_marks_orphaned_runs_failed(tmp_path: Path, clock: FixedClock) -> None:
    from app.infrastructure.database.models import AgentExecutionRow

    c = await make_container(make_settings(tmp_path), clock)
    async with c.uow_factory() as uow:
        await uow.executions.add(
            AgentExecutionRow(
                id="orphan", instruction="x", status="RUNNING", principal_subject="u",
                principal={}, llm_provider="mock", model="m", state={},
                created_at=clock.now(), updated_at=clock.now(),
            )
        )  # fmt: skip
    assert await c.service.recover_interrupted() == 1
    async with c.uow_factory() as uow:
        row = await uow.executions.get("orphan")
        assert row is not None and row.status == "FAILED" and row.stop_reason == "process_restarted"
    await c.close()


async def test_create_schema_with_metadata_is_equivalent(tmp_path: Path, clock: FixedClock) -> None:
    # Guard against the test fixtures (create_all) drifting from the migrations.
    c = build_container(make_settings(tmp_path), clock=clock)
    async with c.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        diff = await conn.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    assert diff == []
    await c.close()
