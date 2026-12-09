"""FastAPI application factory.

Run locally from `backend/`:
    uvicorn app.main:create_app --factory --reload

There is deliberately no module-level `app`: importing this module has no side
effects, and building the app only wires routes, middleware and handlers. It
opens no connections to databases or other services.
"""

from fastapi import FastAPI

from app import __version__
from app.api import health
from app.core.config import Settings, get_settings
from app.core.errors import RequestContextMiddleware, register_error_handlers
from app.core.logging import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_format=settings.log_json)

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    # Routes read settings via app.api.deps.get_app_settings, so each app
    # instance (e.g. one per test) uses the settings it was built with.
    app.state.settings = settings
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    return app
