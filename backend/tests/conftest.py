"""Shared fixtures. Tests never read the developer's real `.env` file."""

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


@pytest.fixture
def settings() -> Settings:
    # _env_file=None: ignore .env so tests behave the same on every machine.
    return Settings(_env_file=None, environment="test", log_level="INFO", log_json=True)


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # raise_server_exceptions=False: return the 500 response clients would see,
    # instead of re-raising the exception inside the test.
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
