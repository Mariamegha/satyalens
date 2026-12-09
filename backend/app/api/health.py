"""Health endpoints.

- `GET /health`: liveness. "Is the API process up?" Touches no dependency, so a
  database or storage outage never makes the process look dead (and get restarted).
- `GET /health/ready`: readiness. "Can the API serve real traffic?" Checks, in
  parallel and each with a time budget, the database (`SELECT 1` through the
  app's pool), object storage (the media bucket is reachable) and the task queue
  (the Redis broker is reachable). 503 if any fails.
"""

import asyncio
import logging
from collections.abc import Awaitable
from typing import Literal

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from app import __version__
from app.api.deps import DbSessionDep, SettingsDep, StorageDep, TaskQueueDep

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


async def _run_check(name: str, check: Awaitable[object], timeout: float) -> CheckStatus:
    try:
        async with asyncio.timeout(timeout):
            await check
    except Exception as exc:  # any failure means "not ready"; details stay server-side
        # Log only the error type: driver messages can contain hosts, users or buckets.
        logger.warning(
            "readiness check failed", extra={"check": name, "error_type": type(exc).__name__}
        )
        return "unavailable"
    return "ok"


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="API readiness check (database, object storage, task queue)",
    responses={503: {"model": ReadinessResponse, "description": "A dependency is unavailable"}},
)
async def ready(
    session: DbSessionDep,
    storage: StorageDep,
    task_queue: TaskQueueDep,
    settings: SettingsDep,
) -> ReadinessResponse | JSONResponse:
    database, object_storage, queue = await asyncio.gather(
        _run_check("database", session.execute(text("SELECT 1")), settings.db_ready_timeout),
        _run_check("object_storage", storage.check(), settings.storage_ready_timeout),
        _run_check("task_queue", task_queue.check(), settings.task_queue_ready_timeout),
    )
    checks: dict[str, CheckStatus] = {
        "database": database,
        "object_storage": object_storage,
        "task_queue": queue,
    }
    if all(result == "ok" for result in checks.values()):
        return ReadinessResponse(status="ready", checks=checks)
    body = ReadinessResponse(status="unavailable", checks=checks)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body.model_dump())
