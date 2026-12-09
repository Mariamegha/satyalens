"""Typed application settings, read from environment variables and the repo-root `.env`.

Only settings the code actually uses are declared here. Other keys in `.env`
(MinIO, LLM credentials) are ignored until a phase needs them, so secrets are
never loaded into objects that do not need them. Secrets that are needed (the
database password) are held as `SecretStr`, which never shows its value in
`repr()`, logs or `model_dump()`.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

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

    # --- PostgreSQL: same variable names docker-compose uses ---
    postgres_user: str = "satyalens"
    postgres_password: SecretStr = SecretStr("")
    postgres_db: str = "satyalens"
    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)

    # --- Connection pool (small, local-development defaults; tune per deployment) ---
    db_pool_size: int = Field(default=5, ge=1)  # connections kept open
    db_max_overflow: int = Field(default=5, ge=0)  # extra connections under burst load
    db_pool_timeout: float = Field(default=10.0, gt=0)  # seconds to wait for a free connection
    db_pool_recycle: int = Field(default=1800, ge=-1)  # seconds before a connection is replaced
    db_connect_timeout: float = Field(default=5.0, gt=0)  # seconds to open a new connection
    db_ready_timeout: float = Field(default=3.0, gt=0)  # budget for the /health/ready check

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are on everywhere except production."""
        return self.environment != "production"

    @property
    def database_url(self) -> URL:
        """SQLAlchemy URL for the async (asyncpg) driver.

        Built with `URL.create`, so special characters in the password are
        escaped correctly. `str(url)` and `repr(url)` mask the password as `***`.
        """
        return URL.create(
            drivername="postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings (cached; use as a FastAPI dependency)."""
    return Settings()
