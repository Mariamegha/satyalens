"""FastAPI application factory.

Run locally from `backend/`:
    uvicorn app.main:create_app --factory --reload

There is deliberately no module-level `app`: importing this module has no side
effects, and building the app only wires routes, middleware and handlers. It
opens no connections to databases or other services. The database engine, the
object-storage client and the Celery publisher are created in the lifespan (still
without connecting) and released on shutdown. The Celery *worker* is a separate
process (app/worker/main.py); the API only publishes tasks. The schema is managed
only by Alembic; the app never calls `create_all()`.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api import health
from app.api.v1 import api_router
from app.core.config import Settings, get_settings
from app.core.errors import RequestContextMiddleware, register_error_handlers
from app.core.limits import MULTIPART_OVERHEAD_BYTES, BodySizeLimitMiddleware
from app.core.logging import configure_logging
from app.db.session import create_db_engine, create_session_factory
from app.media.probe import build_prober
from app.services.task_queue import CeleryTaskQueue
from app.storage.object_storage import S3ObjectStorage
from app.worker.celery_app import create_celery_app

logger = logging.getLogger("app.lifespan")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    engine = create_db_engine(settings)  # configures the pool; no connection yet
    app.state.db_engine = engine
    app.state.db_session_factory = create_session_factory(engine)
    app.state.storage = S3ObjectStorage.from_settings(settings)  # no connection yet
    app.state.media_prober = build_prober(settings)
    # Publisher only: the API sends tasks by name and never runs them. No connection yet.
    celery_app = create_celery_app(settings, with_result_backend=False)
    app.state.task_queue = CeleryTaskQueue(celery_app, timeout=settings.celery_publish_timeout)
    # Log where we point, never the credentials.
    logger.info(
        "resources initialised",
        extra={
            "db_host": settings.postgres_host,
            "db_port": settings.postgres_port,
            "db_name": settings.postgres_db,
            "storage_endpoint": settings.s3_endpoint_url,
            "storage_bucket": settings.s3_bucket,
            "redis_host": settings.redis_host,
            "redis_port": settings.redis_port,
            "ffprobe_available": app.state.media_prober is not None,
        },
    )
    if app.state.media_prober is None:
        logger.warning(
            "ffprobe not found: uploads are %s",
            "rejected (FFPROBE_REQUIRED=true)"
            if settings.ffprobe_required
            else "accepted without decode/duration checks",
        )
    try:
        yield
    finally:
        celery_app.close()  # releases the broker connection pool, if one was opened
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
    # Middleware added last runs first: RequestContext (request id) wraps BodySizeLimit.
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_body_bytes=settings.video_max_bytes + MULTIPART_OVERHEAD_BYTES,
    )
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(api_router)
    return app
