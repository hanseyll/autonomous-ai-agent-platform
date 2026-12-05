"""Single-service deployment: hosted database URLs, production guards, the served console."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from app.core.clock import FixedClock
from app.core.config import Settings
from app.main import CONSOLE_CSP, create_app
from tests.conftest import make_container, make_settings

GOOD_KEY = "k" * 32


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg, arg-type]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (
            "postgresql://u:p@ep-x.us-east-1.aws.neon.tech/neondb"
            "?sslmode=require&channel_binding=require",
            "postgresql+asyncpg://u:p@ep-x.us-east-1.aws.neon.tech/neondb?ssl=require",
        ),
        ("postgres://u:p@host:5432/db", "postgresql+asyncpg://u:p@host:5432/db"),
        ("postgresql://u:p@host/db?channel_binding=require", "postgresql+asyncpg://u:p@host/db"),
        ("postgresql+asyncpg://u:p@host/db", "postgresql+asyncpg://u:p@host/db"),
        ("sqlite+aiosqlite:///x.db", "sqlite+aiosqlite:///x.db"),
    ],
)
def test_hosted_database_urls_are_converted_for_asyncpg(given: str, expected: str) -> None:
    assert _settings(database_url=given).database_url == expected


@pytest.mark.parametrize(
    ("api_keys", "message"),
    [
        ("", "requires API_KEYS"),
        ("demo:operator:local-demo-operator-key-but-long-enough", "local demo API keys"),
        ("ana:operator:short-key-0123456789", "at least 32"),
        (f"ana:operator:{GOOD_KEY},ben:viewer:short-key-0123456789", "at least 32"),
    ],
)
def test_production_refuses_unsafe_keys(api_keys: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _settings(app_env="production", api_keys=api_keys)


def test_production_with_openai_needs_its_key() -> None:
    with pytest.raises(ValidationError, match="OPENAI_API_KEY"):
        _settings(app_env="production", api_keys=f"ana:operator:{GOOD_KEY}", llm_provider="openai")


def test_production_accepts_long_private_keys() -> None:
    s = _settings(app_env="production", api_keys=f"ana:operator+approver:{GOOD_KEY}")
    assert s.app_env == "production"
    # The guards apply to production only; local runs keep the demo keys.
    assert _settings(api_keys="demo:operator:local-demo-operator-key").app_env == "development"


@pytest.fixture
def console_dir(tmp_path: Path) -> Path:
    root = tmp_path / "static"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>console</title>", encoding="utf-8")
    (root / "assets" / "app-abc123.js").write_text("console.log(1)", encoding="utf-8")
    (root / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("outside the console", encoding="utf-8")
    return root


async def _client(
    tmp_path: Path, clock: FixedClock, **overrides: object
) -> AsyncIterator[httpx.AsyncClient]:
    container = await make_container(make_settings(tmp_path, **overrides), clock)
    app = create_app(container=container)
    app.state.container = container  # ASGITransport does not run the lifespan
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            yield c
    finally:
        await container.close()


async def test_api_serves_the_console(tmp_path: Path, clock: FixedClock, console_dir: Path) -> None:
    async for client in _client(tmp_path, clock, static_dir=str(console_dir)):
        root = await client.get("/")
        assert root.status_code == 200
        assert "<title>console</title>" in root.text
        assert root.headers["content-security-policy"] == CONSOLE_CSP
        assert root.headers["cache-control"] == "no-store"

        # Client-side routes fall back to index.html.
        deep = await client.get("/executions/some-id")
        assert deep.status_code == 200 and "<title>console</title>" in deep.text

        asset = await client.get("/assets/app-abc123.js")
        assert asset.status_code == 200 and asset.text == "console.log(1)"
        assert "immutable" in asset.headers["cache-control"]
        assert (await client.get("/favicon.svg")).text == "<svg/>"

        # The API is unchanged and unknown API paths stay JSON 404s, not the HTML page.
        assert (await client.get("/api/v1/health")).json()["status"] == "ok"
        missing = await client.get("/api/v1/no-such-route")
        assert missing.status_code == 404
        assert "console" not in missing.text

        # Nothing outside the console directory is reachable.
        for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/..%2f..%2fsecret.txt"):
            resp = await client.get(path)
            assert "outside the console" not in resp.text


async def test_metrics_can_be_turned_off(tmp_path: Path, clock: FixedClock) -> None:
    async for client in _client(tmp_path, clock, expose_metrics=False):
        assert (await client.get("/metrics")).status_code == 404
    (tmp_path / "on").mkdir()
    async for client in _client(tmp_path / "on", clock):
        assert (await client.get("/metrics")).status_code == 200


def test_static_dir_without_index_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match=r"index.html"):
        create_app(settings=make_settings(tmp_path, static_dir=str(tmp_path)))
