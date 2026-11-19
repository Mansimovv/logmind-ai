"""FastAPI application factory (`uvicorn app.main:app` or `create_app()` in tests)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.api.errors import install_error_handlers
from app.api.middleware import request_context
from app.api.routes import admin, auth, connections, health, investigations, projects
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.runtime import Runtime
from app.integrations.factory import ConnectionClientFactory
from app.services.investigations import InvestigationQueue
from app.workers.queue import ArqInvestigationQueue

API_PREFIX = "/api/v1"


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    queue: InvestigationQueue | None = None,
    client_factory: ConnectionClientFactory | None = None,
) -> FastAPI:
    settings = settings or (runtime.settings if runtime else get_settings())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(
            level=settings.log_level,
            json_output=settings.log_json,
            redact_emails=settings.redact_emails,
        )
        owned_runtime = runtime is None
        owned_queue: ArqInvestigationQueue | None = None
        if owned_runtime:
            app.state.runtime = Runtime.create(settings)
        if queue is None:
            owned_queue = await ArqInvestigationQueue.connect(settings)
            app.state.queue = owned_queue
        try:
            yield
        finally:
            if owned_queue is not None:
                await owned_queue.close()
            if owned_runtime:
                await app.state.runtime.close()

    docs = settings.api_docs_enabled
    app = FastAPI(
        title="LogMind API",
        version="1.0.0",
        description="AI-assisted, read-only investigation of Grafana Loki logs.",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    # Injected dependencies (tests) are available without running the lifespan.
    if runtime is not None:
        app.state.runtime = runtime
    if queue is not None:
        app.state.queue = queue
    app.state.client_factory = client_factory

    install_error_handlers(app)
    app.middleware("http")(request_context)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    if settings.api_cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.api_cors_origins,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        )

    app.include_router(health.router)
    for router in (
        auth.router,
        projects.router,
        connections.router,
        investigations.router,
        admin.router,
    ):
        app.include_router(router, prefix=API_PREFIX)
    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory app.main:app_factory`."""
    return create_app()
