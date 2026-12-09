"""Health endpoints.

- `GET /health`: liveness. "Is the API process up?" Touches no dependency, so a
  database outage never makes the process look dead (and get restarted).
- `GET /health/ready`: readiness. "Can the API serve real traffic?" Runs
  `SELECT 1` through the app's own database pool; 503 if that fails.
"""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from app import __version__
from app.api.deps import DbSessionDep, SettingsDep

router = APIRouter(tags=["health"])
logger = logging.getLogger("app.health")

CheckStatus = Literal["ok", "unavailable"]


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str
    environment: str


@router.get("/health", response_model=HealthResponse, summary="API liveness check")
def health(settings: SettingsDep) -> HealthResponse:
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=__version__,
        environment=settings.environment,
    )


class ReadinessResponse(BaseModel):
    status: Literal["ready", "unavailable"]
    checks: dict[str, CheckStatus]


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="API readiness check (database connectivity)",
    responses={503: {"model": ReadinessResponse, "description": "A dependency is unavailable"}},
)
async def ready(session: DbSessionDep, settings: SettingsDep) -> ReadinessResponse | JSONResponse:
    try:
        async with asyncio.timeout(settings.db_ready_timeout):
            await session.execute(text("SELECT 1"))
    except Exception as exc:  # any failure means "not ready"; details stay server-side
        # Log only the error type: driver messages can contain host, user or DB names.
        logger.warning(
            "readiness check failed", extra={"check": "database", "error_type": type(exc).__name__}
        )
        body = ReadinessResponse(status="unavailable", checks={"database": "unavailable"})
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body.model_dump()
        )
    return ReadinessResponse(status="ready", checks={"database": "ok"})
