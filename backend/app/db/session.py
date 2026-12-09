"""Async engine and session factory.

Nothing here connects at import time. `create_db_engine` only configures a
pool; the first real connection opens when a session first runs a query.
The FastAPI lifespan (see `app.main`) creates one engine per app and disposes
it on shutdown.
"""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings


def create_db_engine(settings: Settings) -> AsyncEngine:
    """Build the pooled async engine from settings (does not connect)."""
    return create_async_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_recycle=settings.db_pool_recycle,
        # Test each pooled connection before use, so a restarted Postgres does
        # not surface as errors on the first requests afterwards.
        pool_pre_ping=True,
        # Keep bound parameter values out of SQLAlchemy error messages and logs.
        hide_parameters=True,
        connect_args={
            "timeout": settings.db_connect_timeout,
            "server_settings": {"application_name": "satyalens-api"},
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        engine,
        # Objects stay usable after commit without an implicit (async-unsafe) reload.
        expire_on_commit=False,
        autoflush=False,
    )


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one `AsyncSession` per request, always closed afterwards.

    Closing returns the connection to the pool and rolls back anything the route
    did not commit, including when the route raises.
    """
    session_factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "db_session_factory", None
    )
    if session_factory is None:
        raise RuntimeError("Database is not initialised; the app lifespan has not run.")
    async with session_factory() as session:
        yield session
