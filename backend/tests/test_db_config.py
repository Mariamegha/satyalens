"""Database settings, URL construction and engine configuration (no PostgreSQL needed)."""

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.core.config import Settings
from app.db.base import Base
from app.db.session import create_db_engine, create_session_factory

DB_ENV_VARS = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "DB_POOL_SIZE",
    "DB_MAX_OVERFLOW",
    "DB_POOL_TIMEOUT",
    "DB_POOL_RECYCLE",
    "DB_CONNECT_TIMEOUT",
    "DB_READY_TIMEOUT",
)
TRICKY_PASSWORD = "p@ss:w/rd%#?"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in DB_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_database_defaults_match_env_example() -> None:
    settings = Settings(_env_file=None)

    url = settings.database_url
    assert url.drivername == "postgresql+asyncpg"
    assert (url.username, url.host, url.port, url.database) == (
        "satyalens",
        "localhost",
        5432,
        "satyalens",
    )
    assert settings.db_pool_size == 5
    assert settings.db_max_overflow == 5


def test_database_settings_come_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_USER", "alice")
    monkeypatch.setenv("POSTGRES_PASSWORD", "from-env")
    monkeypatch.setenv("POSTGRES_DB", "otherdb")
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "6543")
    monkeypatch.setenv("DB_POOL_SIZE", "20")

    settings = Settings(_env_file=None)

    url = settings.database_url
    assert (url.username, url.host, url.port, url.database) == (
        "alice",
        "db.internal",
        6543,
        "otherdb",
    )
    assert url.password == "from-env"
    assert settings.db_pool_size == 20


def test_special_characters_in_password_are_escaped() -> None:
    settings = Settings(_env_file=None, postgres_password=SecretStr(TRICKY_PASSWORD))

    rendered = settings.database_url.render_as_string(hide_password=False)

    assert TRICKY_PASSWORD not in rendered  # escaped, not raw
    assert make_url(rendered).password == TRICKY_PASSWORD  # and round-trips exactly


def test_password_never_appears_in_repr_str_or_dump() -> None:
    settings = Settings(_env_file=None, postgres_password=SecretStr(TRICKY_PASSWORD))

    for text in (
        repr(settings),
        str(settings),
        str(settings.model_dump()),
        str(settings.database_url),
        repr(settings.database_url),
    ):
        assert TRICKY_PASSWORD not in text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("postgres_port", 0),
        ("postgres_port", 70000),
        ("db_pool_size", 0),
        ("db_max_overflow", -1),
        ("db_pool_timeout", 0),
        ("db_connect_timeout", 0),
    ],
)
def test_invalid_database_settings_are_rejected(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({field: value})


def test_engine_uses_pool_settings_without_connecting() -> None:
    settings = Settings(
        _env_file=None,
        postgres_host="127.0.0.1",
        postgres_port=1,
        db_pool_size=7,
        db_max_overflow=3,
        db_pool_timeout=4.0,
    )

    engine = create_db_engine(settings)  # would raise if it tried to connect to :1

    pool = engine.pool
    assert isinstance(pool, AsyncAdaptedQueuePool)
    assert pool.size() == 7
    assert pool.timeout() == 4.0
    assert pool.checkedout() == 0  # no connection has been opened
    assert engine.url.drivername == "postgresql+asyncpg"
    assert engine.sync_engine.hide_parameters is True


def test_session_factory_settings() -> None:
    engine = create_db_engine(Settings(_env_file=None))
    factory = create_session_factory(engine)

    assert factory.kw["expire_on_commit"] is False
    assert factory.kw["autoflush"] is False
    assert factory.kw["bind"] is engine


def test_metadata_uses_naming_convention() -> None:
    # Table registration itself is covered in test_models.py.
    assert Base.metadata.naming_convention["pk"] == "pk_%(table_name)s"
    assert str(Base.metadata.naming_convention["fk"]).startswith("fk_")
