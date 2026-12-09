"""Shared fixtures. Tests never read the developer's real `.env` file.

The test settings point the database, object storage and Redis at port 1 on
127.0.0.1, where nothing listens, so no unit test can accidentally touch the real
local PostgreSQL, SILO or Redis. Tests that need working dependencies use
fakes (see tests/fakes.py).
"""

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.main import create_app
from tests.fakes import TEST_DB_PASSWORD, TEST_S3_SECRET


@pytest.fixture
def settings() -> Settings:
    # _env_file=None: ignore .env so tests behave the same on every machine.
    return Settings(
        _env_file=None,
        environment="test",
        log_level="INFO",
        log_json=True,
        postgres_host="127.0.0.1",
        postgres_port=1,  # nothing listens here: connection attempts fail fast
        postgres_password=SecretStr(TEST_DB_PASSWORD),
        db_connect_timeout=1.0,
        db_ready_timeout=1.0,
        s3_endpoint_url="http://127.0.0.1:1",
        s3_access_key="test-access-key",
        s3_secret_key=SecretStr(TEST_S3_SECRET),
        s3_connect_timeout=0.5,
        storage_ready_timeout=1.0,
        redis_host="127.0.0.1",
        redis_port=1,
        celery_publish_timeout=1.0,
        task_queue_ready_timeout=1.0,
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # `with` runs the lifespan (engine and storage client created, no connection made).
    # raise_server_exceptions=False: return the 500 response clients would see,
    # instead of re-raising the exception inside the test.
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
