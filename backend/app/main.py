"""FastAPI application factory.

Run locally from `backend/`:
    uvicorn app.main:create_app --factory --reload

There is deliberately no module-level `app`: importing this module has no side
effects, and building the app only wires routes, middleware and handlers. It
opens no connections to databases or other services. The database engine is
created in the lifespan (still without connecting) and disposed on shutdown.
The schema is managed only by Alembic; the app never calls `create_all()`.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api import health
from app.core.config import Settings, get_settings
from app.core.errors import RequestContextMiddleware, register_error_handlers
from app.core.logging import configure_logging
from app.db.session import create_db_engine, create_session_factory

logger = logging.getLogger("app.lifespan")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    engine = create_db_engine(settings)  # configures the pool; no connection yet
    app.state.db_engine = engine
    app.state.db_session_factory = create_session_factory(engine)
    # Log where we point, never the credentials.
    logger.info(
        "database engine created",
        extra={
            "db_host": settings.postgres_host,
            "db_port": settings.postgres_port,
            "db_name": settings.postgres_db,
        },
    )
    try:
        yield
    finally:
        await engine.dispose()
        logger.info("database engine disposed")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_format=settings.log_json)

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        lifespan=lifespan,
    )
    # Routes read settings via app.api.deps.get_app_settings, so each app
    # instance (e.g. one per test) uses the settings it was built with.
    app.state.settings = settings
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    return app
