import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import __version__
from app.core.config import Settings
from app.main import create_app
from tests.fakes import TEST_DB_PASSWORD, FakeSessionFactory

DB_SECRET_MESSAGE = 'password authentication failed for user "secret_admin" at db.internal'


def test_health_returns_ok(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "SatyaLens API",
        "version": __version__,
        "environment": "test",
    }


def test_every_response_carries_a_request_id(client: TestClient) -> None:
    response = client.get("/health")

    request_id = response.headers["X-Request-ID"]
    assert len(request_id) == 32  # uuid4 hex


def test_safe_incoming_request_id_is_echoed(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "trace-abc_123.1"})

    assert response.headers["X-Request-ID"] == "trace-abc_123.1"


def test_unsafe_incoming_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "bad id\twith spaces"})

    assert response.headers["X-Request-ID"] != "bad id\twith spaces"
    assert len(response.headers["X-Request-ID"]) == 32


def test_docs_enabled_outside_production(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_docs_disabled_in_production() -> None:
    prod = Settings(_env_file=None, environment="production")
    with TestClient(create_app(prod)) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/health").status_code == 200


# ---------------------------------------------------------------- liveness vs readiness


def test_liveness_ignores_unreachable_database(client: TestClient) -> None:
    # Test settings point the database at 127.0.0.1:1, where nothing listens.
    assert client.get("/health").status_code == 200


def _client_with_sessions(app: FastAPI, factory: FakeSessionFactory) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.db_session_factory = factory
        yield client


@pytest.fixture
def ready_ok_client(app: FastAPI) -> Iterator[TestClient]:
    yield from _client_with_sessions(app, FakeSessionFactory())


@pytest.fixture
def ready_error_client(app: FastAPI) -> Iterator[TestClient]:
    yield from _client_with_sessions(
        app, FakeSessionFactory(error=ConnectionRefusedError(DB_SECRET_MESSAGE))
    )


@pytest.fixture
def ready_slow_client(app: FastAPI) -> Iterator[TestClient]:
    # Slower than the 1 s db_ready_timeout in the test settings.
    yield from _client_with_sessions(app, FakeSessionFactory(delay=5.0))


def test_ready_when_database_answers(ready_ok_client: TestClient, app: FastAPI) -> None:
    response = ready_ok_client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok"}}
    session = app.state.db_session_factory.sessions[0]
    assert session.executed == ["SELECT 1"]
    assert session.closed


def test_not_ready_when_database_errors(
    ready_error_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.health"):
        response = ready_error_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "checks": {"database": "unavailable"}}
    # The driver's message (user, host) reaches neither the client nor the logs.
    for leaked in ("secret_admin", "db.internal", "password authentication"):
        assert leaked not in response.text
        assert leaked not in caplog.text
    record = next(r for r in caplog.records if r.name == "app.health")
    assert getattr(record, "error_type", None) == "ConnectionRefusedError"


def test_not_ready_when_database_is_too_slow(ready_slow_client: TestClient) -> None:
    response = ready_slow_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "unavailable"}


def test_not_ready_against_real_unreachable_database(settings: Settings) -> None:
    """No mocks: the real engine tries 127.0.0.1:1 and must fail cleanly as 503."""
    with TestClient(create_app(settings)) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "checks": {"database": "unavailable"}}
    for leaked in (TEST_DB_PASSWORD, "127.0.0.1", "asyncpg", "Traceback"):
        assert leaked not in response.text
