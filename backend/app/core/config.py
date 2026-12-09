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
from urllib.parse import quote

from pydantic import AliasChoices, Field, SecretStr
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
        populate_by_name=True,  # allow Settings(s3_bucket=...) alongside env aliases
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

    # --- Object storage (S3 API; locally the SILO service from docker-compose) ---
    # Credentials fall back to the docker-compose MINIO_* variables. Set S3_ACCESS_KEY /
    # S3_SECRET_KEY to use a dedicated, least-privilege key instead of the root user.
    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = Field(
        default="", validation_alias=AliasChoices("S3_ACCESS_KEY", "MINIO_ROOT_USER")
    )
    s3_secret_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("S3_SECRET_KEY", "MINIO_ROOT_PASSWORD"),
    )
    s3_bucket: str = Field(
        default="satyalens-media", validation_alias=AliasChoices("S3_BUCKET", "MINIO_BUCKET")
    )
    s3_region: str = "us-east-1"
    s3_connect_timeout: float = Field(default=3.0, gt=0)
    s3_read_timeout: float = Field(default=60.0, gt=0)
    storage_ready_timeout: float = Field(default=3.0, gt=0)  # budget for /health/ready

    # --- Redis / Celery (background jobs) ---
    # The URLs are built from these parts, so a password is never hardcoded or logged.
    redis_host: str = "localhost"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_password: SecretStr = SecretStr("")  # empty = no AUTH (local docker-compose)
    celery_broker_db: int = Field(default=0, ge=0)
    celery_result_db: int = Field(default=1, ge=0)
    celery_result_expires: int = Field(default=86400, ge=60)  # seconds to keep task results
    # Budget for publishing a task from the API; on expiry the upload is rolled back (503).
    celery_publish_timeout: float = Field(default=3.0, gt=0)
    task_queue_ready_timeout: float = Field(default=3.0, gt=0)  # budget for /health/ready

    # --- Video submission limits ---
    video_max_bytes: int = Field(default=200 * 1024 * 1024, ge=1)  # 200 MiB
    video_max_duration_seconds: float = Field(default=180.0, gt=0)  # project scope: <= 3 min
    # ffprobe validates the container and measures duration. Empty = look it up on PATH.
    ffprobe_path: str = ""
    # true: reject uploads when ffprobe is unavailable. false: accept them without a
    # duration check (duration stays NULL) and log a warning.
    ffprobe_required: bool = False
    ffprobe_timeout: float = Field(default=30.0, gt=0)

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

    def redis_url(self, db: int) -> str:
        """`redis://[:password@]host:port/db`. Contains the password: never log it."""
        password = self.redis_password.get_secret_value()
        auth = f":{quote(password, safe='')}@" if password else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}/{db}"

    @property
    def celery_broker_url(self) -> str:
        return self.redis_url(self.celery_broker_db)

    @property
    def celery_result_backend(self) -> str:
        return self.redis_url(self.celery_result_db)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings (cached; use as a FastAPI dependency)."""
    return Settings()
