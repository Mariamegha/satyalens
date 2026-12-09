from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import ENV_FILE, REPO_ROOT, Settings, get_settings

APP_ENV_VARS = ("APP_NAME", "ENVIRONMENT", "LOG_LEVEL", "LOG_JSON")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make sure the developer's shell environment cannot change test outcomes."""
    for name in APP_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_defaults_without_env_file() -> None:
    settings = Settings(_env_file=None)

    assert settings.app_name == "SatyaLens API"
    assert settings.environment == "local"
    assert settings.log_level == "INFO"
    assert settings.log_json is True
    assert settings.docs_enabled is True


def test_environment_variables_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LOG_JSON", "false")

    settings = Settings(_env_file=None)

    assert settings.environment == "production"
    assert settings.log_level == "DEBUG"
    assert settings.log_json is False
    assert settings.docs_enabled is False


def test_invalid_values_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "LOUD")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_env_file_is_read_and_unrelated_keys_ignored(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("APP_NAME=From File\nMINIO_ROOT_PASSWORD=not-for-this-object\n")

    settings = Settings(_env_file=env_file)

    assert settings.app_name == "From File"
    # Secrets for services the API does not use yet are not loaded at all.
    assert "minio_root_password" not in settings.model_dump()


def test_env_file_points_at_repo_root() -> None:
    assert ENV_FILE == REPO_ROOT / ".env"
    assert (REPO_ROOT / "backend" / "pyproject.toml").is_file()


def test_get_settings_is_cached() -> None:
    get_settings.cache_clear()
    try:
        assert get_settings() is get_settings()
    finally:
        get_settings.cache_clear()
