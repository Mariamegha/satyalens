import logging

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

SECRET = "postgres://admin:hunter2@db/internal"


@pytest.fixture
def failing_app(app: FastAPI) -> FastAPI:
    """The real app plus test-only routes that fail in different ways."""

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError(f"could not connect to {SECRET}")

    @app.get("/forbidden")
    def forbidden() -> None:
        raise HTTPException(status_code=403, detail="Not allowed.")

    @app.get("/http-500")
    def http_500() -> None:
        raise HTTPException(status_code=503, detail=f"upstream {SECRET} down")

    @app.get("/items/{item_id}")
    def item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    return app


@pytest.fixture
def failing_client(failing_app: FastAPI) -> TestClient:
    return TestClient(failing_app, raise_server_exceptions=False)


def test_unhandled_exception_returns_generic_500(failing_client: TestClient) -> None:
    response = failing_client.get("/boom")

    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "internal_error"
    assert error["request_id"] == response.headers["X-Request-ID"]
    # Nothing internal leaks: no exception text, type, credentials or traceback.
    body = response.text
    for leaked in (SECRET, "hunter2", "RuntimeError", "Traceback", "could not connect"):
        assert leaked not in body


def test_unhandled_exception_is_logged_server_side(
    failing_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="app.errors"):
        response = failing_client.get("/boom")

    records = [r for r in caplog.records if r.name == "app.errors"]
    assert len(records) == 1
    assert records[0].exc_info is not None  # full traceback kept for operators
    assert getattr(records[0], "request_id", None) == response.headers["X-Request-ID"]


def test_http_exception_uses_error_envelope(failing_client: TestClient) -> None:
    response = failing_client.get("/forbidden")

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert response.json()["error"]["message"] == "Not allowed."


def test_server_side_http_exception_hides_detail(failing_client: TestClient) -> None:
    response = failing_client.get("/http-500")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "internal_error"
    assert SECRET not in response.text


def test_unknown_route_returns_404_envelope(client: TestClient) -> None:
    response = client.get("/does-not-exist")

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["request_id"] == response.headers["X-Request-ID"]


def test_wrong_method_returns_405_envelope(client: TestClient) -> None:
    response = client.post("/health")

    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"


def test_validation_error_does_not_echo_input(failing_client: TestClient) -> None:
    response = failing_client.get("/items/not-a-number-secret-input")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"][0]["loc"] == ["path", "item_id"]
    assert "not-a-number-secret-input" not in response.text
