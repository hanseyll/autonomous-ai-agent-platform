"""FastAPI application factory."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app import __version__
from app.api.errors import install_error_handlers
from app.api.routes import executions, system
from app.container import Container, build_container
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger, request_id_var
from app.infrastructure.database.seed import seed_demo_data

log = get_logger(__name__)


def create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI:
    settings = settings or (container.settings if container else get_settings())
    configure_logging(settings.log_level, json=settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        c = container or build_container(settings)
        app.state.container = c
        if settings.seed_demo_data:
            async with c.uow_factory() as uow:
                seeded = await seed_demo_data(uow.session, c.clock)
            log.info("startup.seed", created=seeded, order_dates_refreshed=True)
        recovered = await c.service.recover_interrupted()
        async with c.uow_factory() as uow:
            purged = await c.memory.purge_expired(uow)
        log.info(
            "startup.ready",
            llm_provider=c.llm.name,
            model=c.llm.model,
            redis=bool(settings.redis_url),
            auth_configured=c.authenticator.configured,
            interrupted_executions_failed=recovered,
            expired_memories_purged=purged,
        )
        try:
            yield
        finally:
            if container is None:
                await c.close()
            else:
                await c.service.shutdown()

    app = FastAPI(
        title="Autonomous AI Agent Platform",
        version=__version__,
        description=(
            "Operations agent for customer orders and support tickets. Every action is "
            "validated, authorized, approval-gated when risky, executed idempotently and traced."
        ),
        lifespan=lifespan,
    )
    install_error_handlers(app)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "X-API-Key", "Content-Type", "Idempotency-Key"],
        )

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = request.headers.get("x-request-id", "")[:64] or secrets.token_hex(8)
        token = request_id_var.set(rid)
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.include_router(executions.router, prefix="/api/v1")
    app.include_router(system.router, prefix="/api/v1")

    if settings.expose_metrics:

        @app.get("/metrics", include_in_schema=False)
        async def prometheus_metrics() -> Response:
            return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    if settings.static_dir:
        _serve_console(app, Path(settings.static_dir))
    return app


# Same policy as frontend/nginx.conf: the console loads only its own files and calls only /api.
CONSOLE_CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"
)
_NOT_CONSOLE = ("api/", "docs", "redoc", "openapi.json", "metrics")


def _serve_console(app: FastAPI, root: Path) -> None:
    """Serve the built React console from the API process (single-service deployments).

    Registered after every API route, so it only sees paths nothing else matched. Files
    under `root` are served as they are; any other path gets index.html, because the console
    routes on the client. API-looking paths keep a JSON 404 instead of the HTML page.
    """
    root = root.resolve()
    index = root / "index.html"
    if not index.is_file():
        raise RuntimeError(f"STATIC_DIR has no index.html: {root}")

    @app.get("/{path:path}", include_in_schema=False)
    async def console(path: str) -> FileResponse:
        if path.startswith(_NOT_CONSOLE):
            raise HTTPException(status_code=404, detail="Not Found")
        target = (root / path).resolve()
        if path and target.is_file() and target.is_relative_to(root):
            response = FileResponse(target)
            if path.startswith("assets/"):  # content-hashed by Vite
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return response
        response = FileResponse(index)
        response.headers["Content-Security-Policy"] = CONSOLE_CSP
        return response


def get_app() -> FastAPI:  # uvicorn --factory app.main:get_app
    return create_app()
