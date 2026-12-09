"""`get_db_session` dependency and engine lifecycle (no PostgreSQL needed)."""

from collections.abc import Iterator
from typing import Any

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api.deps import DbSessionDep
from app.core.config import Settings
from app.main import create_app
from tests.fakes import FakeSessionFactory


@pytest.fixture
def session_app(app: FastAPI) -> FastAPI:
    """The real app plus test-only routes that use the session dependency."""

    @app.get("/uses-db")
    async def uses_db(session: DbSessionDep) -> dict[str, str]:
        return {"session_type": type(session).__name__}

    @app.get("/uses-db-then-fails")
    async def uses_db_then_fails(session: DbSessionDep) -> None:
        raise RuntimeError("route failed after opening a session")

    return app


@pytest.fixture
def fake_factory() -> FakeSessionFactory:
    return FakeSessionFactory()


@pytest.fixture
def session_client(session_app: FastAPI, fake_factory: FakeSessionFactory) -> Iterator[TestClient]:
    with TestClient(session_app, raise_server_exceptions=False) as client:
        # Lifespan has built the real factory; swap in the fake for these tests.
        session_app.state.db_session_factory = fake_factory
        yield client


def test_lifespan_creates_real_engine_and_session_factory(session_app: FastAPI) -> None:
    with TestClient(session_app):
        assert isinstance(session_app.state.db_engine, AsyncEngine)
        assert isinstance(session_app.state.db_session_factory, async_sessionmaker)


def test_dependency_yields_real_async_session(session_app: FastAPI) -> None:
    # Creating a session does not connect, so this works with no database running.
    with TestClient(session_app) as client:
        response = client.get("/uses-db")

    assert response.status_code == 200
    assert response.json() == {"session_type": AsyncSession.__name__}


def test_session_is_closed_after_successful_request(
    session_client: TestClient, fake_factory: FakeSessionFactory
) -> None:
    response = session_client.get("/uses-db")

    assert response.status_code == 200
    assert len(fake_factory.sessions) == 1
    assert fake_factory.sessions[0].entered
    assert fake_factory.sessions[0].closed


def test_session_is_closed_when_route_raises(
    session_client: TestClient, fake_factory: FakeSessionFactory
) -> None:
    response = session_client.get("/uses-db-then-fails")

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert fake_factory.sessions[0].closed


def test_each_request_gets_its_own_session(
    session_client: TestClient, fake_factory: FakeSessionFactory
) -> None:
    session_client.get("/uses-db")
    session_client.get("/uses-db")

    assert len(fake_factory.sessions) == 2
    assert fake_factory.sessions[0] is not fake_factory.sessions[1]
    assert all(s.closed for s in fake_factory.sessions)


def test_dependency_without_lifespan_fails_safely(session_app: FastAPI) -> None:
    # No `with`: lifespan never ran, so there is no session factory.
    client = TestClient(session_app, raise_server_exceptions=False)

    response = client.get("/uses-db")

    assert response.status_code == 500
    assert "lifespan" not in response.text  # internal detail stays server-side


def test_engine_is_disposed_on_shutdown(
    session_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    disposed: list[AsyncEngine] = []
    original_dispose = AsyncEngine.dispose

    async def spy_dispose(self: AsyncEngine, close: bool = True) -> None:
        disposed.append(self)
        await original_dispose(self, close)

    monkeypatch.setattr(AsyncEngine, "dispose", spy_dispose)

    with TestClient(session_app):
        engine = session_app.state.db_engine
        assert disposed == []

    assert disposed == [engine]


def test_startup_and_liveness_never_connect_to_postgres(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Any] = []

    async def no_connect(*args: Any, **kwargs: Any) -> None:
        attempts.append(args)
        raise AssertionError("tried to connect to PostgreSQL")

    monkeypatch.setattr(asyncpg, "connect", no_connect)

    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    assert attempts == []
