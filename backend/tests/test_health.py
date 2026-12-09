import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import __version__
from app.core.config import Settings
from app.main import create_app
from tests.fakes import (
    TEST_DB_PASSWORD,
    TEST_S3_SECRET,
    FakeSessionFactory,
    FakeStorage,
    FakeTaskQueue,
)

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

ALL_OK = {"database": "ok", "object_storage": "ok", "task_queue": "ok"}


def test_liveness_ignores_unreachable_dependencies(client: TestClient) -> None:
    # Test settings point the database and storage at 127.0.0.1:1, where nothing listens.
    assert client.get("/health").status_code == 200


def _ready_client(
    app: FastAPI,
    sessions: FakeSessionFactory,
    storage: FakeStorage,
    queue: FakeTaskQueue | None = None,
) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.db_session_factory = sessions
        app.state.storage = storage
        app.state.task_queue = queue or FakeTaskQueue()
        yield client


@pytest.fixture
def ready_ok_client(app: FastAPI) -> Iterator[TestClient]:
    yield from _ready_client(app, FakeSessionFactory(), FakeStorage())


@pytest.fixture
def ready_db_error_client(app: FastAPI) -> Iterator[TestClient]:
    yield from _ready_client(
        app, FakeSessionFactory(error=ConnectionRefusedError(DB_SECRET_MESSAGE)), FakeStorage()
    )


@pytest.fixture
def ready_db_slow_client(app: FastAPI) -> Iterator[TestClient]:
    # Slower than the 1 s db_ready_timeout in the test settings.
    yield from _ready_client(app, FakeSessionFactory(delay=5.0), FakeStorage())


@pytest.fixture
def ready_storage_error_client(app: FastAPI) -> Iterator[TestClient]:
    yield from _ready_client(app, FakeSessionFactory(), FakeStorage(fail_check=True))


@pytest.fixture
def ready_queue_error_client(app: FastAPI) -> Iterator[TestClient]:
    yield from _ready_client(
        app, FakeSessionFactory(), FakeStorage(), FakeTaskQueue(fail_check=True)
    )


def test_ready_when_all_dependencies_answer(ready_ok_client: TestClient, app: FastAPI) -> None:
    response = ready_ok_client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": ALL_OK}
    session = app.state.db_session_factory.sessions[0]
    assert session.executed == ["SELECT 1"]
    assert session.closed


def test_not_ready_when_database_errors(
    ready_db_error_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.health"):
        response = ready_db_error_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "unavailable", "object_storage": "ok", "task_queue": "ok"},
    }
    # The driver's message (user, host) reaches neither the client nor the logs.
    for leaked in ("secret_admin", "db.internal", "password authentication"):
        assert leaked not in response.text
        assert leaked not in caplog.text
    record = next(r for r in caplog.records if r.name == "app.health")
    assert getattr(record, "error_type", None) == "ConnectionRefusedError"


def test_not_ready_when_database_is_too_slow(ready_db_slow_client: TestClient) -> None:
    response = ready_db_slow_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"


def test_not_ready_when_storage_is_unavailable(ready_storage_error_client: TestClient) -> None:
    response = ready_storage_error_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "ok", "object_storage": "unavailable", "task_queue": "ok"},
    }


def test_not_ready_when_task_queue_is_unavailable(ready_queue_error_client: TestClient) -> None:
    response = ready_queue_error_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "ok", "object_storage": "ok", "task_queue": "unavailable"},
    }


def test_not_ready_against_real_unreachable_dependencies(settings: Settings) -> None:
    """No mocks: the real engine, S3 client and Celery publisher try 127.0.0.1:1 and
    fail cleanly as 503."""
    with TestClient(create_app(settings)) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {
            "database": "unavailable",
            "object_storage": "unavailable",
            "task_queue": "unavailable",
        },
    }
    for leaked in (TEST_DB_PASSWORD, TEST_S3_SECRET, "127.0.0.1", "asyncpg", "Traceback"):
        assert leaked not in response.text
