"""Fixtures for the opt-in integration tests (`pytest -m integration`).

Each test session creates a throwaway database (`satyalens_it_<random>`), migrates
it to head with Alembic, and drops it at the end. The development database is
never touched.
"""

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from alembic import command

from app.core.config import Settings, get_settings
from tests.integration.helpers import admin_sql, alembic_config


@pytest.fixture(scope="session")
def temp_database() -> Iterator[str]:
    real = Settings()  # repo-root .env: needs the local docker-compose Postgres
    name = f"satyalens_it_{uuid.uuid4().hex[:12]}"
    try:
        asyncio.run(admin_sql(f'CREATE DATABASE "{name}"', real))
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"PostgreSQL not reachable for integration tests ({type(exc).__name__})")
    try:
        yield name
    finally:
        asyncio.run(admin_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)', real))


@pytest.fixture(scope="session")
def migrated_settings(temp_database: str) -> Iterator[Settings]:
    """Settings pointing at the temp database, migrated to head via Alembic."""
    mp = pytest.MonkeyPatch()
    mp.setenv("POSTGRES_DB", temp_database)
    get_settings.cache_clear()  # migrations/env.py reads get_settings()
    try:
        command.upgrade(alembic_config(), "head")
        yield Settings()
    finally:
        get_settings.cache_clear()
        mp.undo()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
