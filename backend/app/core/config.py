"""Typed application settings, read from environment variables and the repo-root `.env`.

Only settings the code actually uses are declared here. Other keys in `.env`
(database, MinIO, LLM credentials) are ignored until a phase needs them, so
secrets are never loaded into objects that do not need them.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> parents[3] is the repository root.
REPO_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = REPO_ROOT / ".env"

Environment = Literal["local", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    """Application settings. Environment variables override values from `.env`."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",  # .env holds keys for other services; ignore them here
        case_sensitive=False,
    )

    app_name: str = "SatyaLens API"
    environment: Environment = "local"
    log_level: LogLevel = "INFO"
    # JSON logs for machines (default); set LOG_JSON=false for readable dev output.
    log_json: bool = True

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are on everywhere except production."""
        return self.environment != "production"


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings (cached; use as a FastAPI dependency)."""
    return Settings()
