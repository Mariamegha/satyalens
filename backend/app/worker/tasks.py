"""Celery tasks.

`process_video` is the entry point of the verification pipeline. Its first (and,
in F1.1, only) step is media ingestion: inspect the stored video with ffprobe,
validate it and store its metadata (see app/worker/ingestion.py). Later phases
add audio, frames, ASR, OCR and verification after it.

Retry safety:
- Only ids travel through Redis; the worker reads the video from object storage
  into a private temp dir that is always removed.
- The task never creates verification runs (the API creates exactly one per
  submission). Metadata is stored by UPDATE on the video, and a video that was
  already inspected is skipped, so redeliveries and retries never duplicate
  results. Each attempt is logged as its own `agent_runs` row (ADR 0002).
- Transient errors (database, storage, ffprobe unavailable) are retried with
  backoff. When retries run out, or on an unexpected error, `on_failure` marks
  the run and video FAILED so nothing stays "running" forever.
"""

import asyncio
import functools
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from celery import Task, shared_task
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings, get_settings
from app.media.probe import MediaProber, build_prober
from app.repositories.processing import SqlProcessingRepository
from app.services.media_inspection import MediaInspectionService
from app.storage.object_storage import ObjectStorage, S3ObjectStorage
from app.worker.ingestion import (
    TRANSIENT_MEDIA_ERRORS,
    IngestionOutcome,
    IngestionResult,
    ingest_video,
    transient_error_type,
)
from app.worker.names import PROCESS_VIDEO_TASK

logger = logging.getLogger("app.worker")

Outcome = IngestionOutcome | Literal["invalid_arguments"]

# Transient failures worth retrying (database/network/storage/ffprobe unavailable).
# Anything else is a bug or bad data: retrying would only repeat it.
RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    OperationalError,
    InterfaceError,
    ConnectionError,
    TimeoutError,
    OSError,
    *TRANSIENT_MEDIA_ERRORS,
)
MAX_RETRIES = 5
ABANDONED_MESSAGE = "Processing could not be completed. Please submit the video again."


class TransientTaskError(Exception):
    """A retryable failure, with a message that is safe to log and store.

    Celery logs the retry reason and the final failure (and stores it as the task
    result) using the exception's message. Driver messages can contain hosts or
    user names, so transient errors are replaced by this exception, which carries
    only the error type.
    """


class ProcessVideoResult(TypedDict):
    outcome: Outcome
    video_id: str
    verification_run_id: str
    error_code: NotRequired[str]


@dataclass(frozen=True)
class WorkerDependencies:
    storage: ObjectStorage
    prober: MediaProber | None


@functools.cache
def get_worker_dependencies() -> WorkerDependencies:
    """Built once per worker process (no connection is opened here)."""
    settings = get_settings()
    prober = build_prober(settings)
    if prober is None:
        logger.error("ffprobe not found on this worker; media inspection will fail")
    return WorkerDependencies(S3ObjectStorage.from_settings(settings), prober)


def create_worker_engine(settings: Settings) -> AsyncEngine:
    """A fresh NullPool engine per task: each task runs its own event loop
    (`asyncio.run`), and pooled asyncpg connections cannot cross event loops."""
    return create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={
            "timeout": settings.db_connect_timeout,
            "server_settings": {"application_name": "satyalens-worker"},
        },
    )


async def run_ingestion(
    video_id: uuid.UUID, run_id: uuid.UUID, log_ctx: dict[str, object]
) -> IngestionResult:
    settings = get_settings()
    deps = get_worker_dependencies()
    engine = create_worker_engine(settings)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await ingest_video(
                video_id,
                run_id,
                repository=SqlProcessingRepository(session),
                inspector=MediaInspectionService(settings, deps.storage, deps.prober),
                log_ctx=log_ctx,
            )
    finally:
        await engine.dispose()


async def mark_abandoned(
    video_id: uuid.UUID, run_id: uuid.UUID, error_type: str, message: str
) -> None:
    engine = create_worker_engine(get_settings())
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await SqlProcessingRepository(session).record_processing_abandoned(
                video_id, run_id, error_type, message
            )
    finally:
        await engine.dispose()


def _parse_ids(video_id: Any, run_id: Any) -> tuple[uuid.UUID, uuid.UUID] | None:
    try:
        return uuid.UUID(video_id), uuid.UUID(run_id)
    except (ValueError, TypeError, AttributeError):
        return None


class ProcessVideoTask(Task[Any, Any]):
    def on_failure(
        self,
        exc: Exception,
        task_id: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        einfo: Any,
    ) -> None:
        """Retries exhausted or unexpected error: close the run as FAILED."""
        ids = _parse_ids(*args[:2]) if len(args) >= 2 else None
        if ids is None:
            return
        error_type = (
            "processing_unavailable" if isinstance(exc, TransientTaskError) else "internal_error"
        )
        log_ctx = {"task_id": task_id, "video_id": str(ids[0]), "verification_run_id": str(ids[1])}
        try:
            asyncio.run(mark_abandoned(ids[0], ids[1], error_type, ABANDONED_MESSAGE))
            logger.error(
                "process_video gave up; run marked failed",
                extra={**log_ctx, "error_type": error_type},
            )
        except Exception as mark_exc:
            logger.error(
                "process_video gave up and could not mark the run failed",
                extra={**log_ctx, "error_type": type(mark_exc).__name__},
            )


@shared_task(
    bind=True,
    base=ProcessVideoTask,
    name=PROCESS_VIDEO_TASK,
    autoretry_for=(TransientTaskError,),
    max_retries=MAX_RETRIES,
    retry_backoff=2,  # 2 s, 4 s, 8 s, ... between attempts
    retry_backoff_max=60,
    retry_jitter=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def process_video(
    self: ProcessVideoTask, video_id: str, verification_run_id: str
) -> ProcessVideoResult:
    log_ctx: dict[str, object] = {
        "task_id": self.request.id,
        "attempt": self.request.retries + 1,
        "video_id": video_id,
        "verification_run_id": verification_run_id,
    }
    ids = _parse_ids(video_id, verification_run_id)
    if ids is None:
        logger.error("process_video called with invalid ids; not retrying", extra=log_ctx)
        return _result("invalid_arguments", video_id, verification_run_id)

    try:
        result = asyncio.run(run_ingestion(ids[0], ids[1], log_ctx))
    except RETRYABLE_ERRORS as exc:
        error_type = transient_error_type(exc)
        logger.warning(
            "process_video: temporary failure; will retry",
            extra={**log_ctx, "error_type": error_type},
        )
        # `from None`: the original message must not reach Celery's logs or results.
        # autoretry_for schedules the retry with backoff.
        raise TransientTaskError(f"temporary failure ({error_type})") from None

    logger.info("process_video finished", extra={**log_ctx, "outcome": result.outcome})
    return _result(result.outcome, video_id, verification_run_id, result.error_code)


def _result(
    outcome: Outcome, video_id: str, run_id: str, error_code: str | None = None
) -> ProcessVideoResult:
    result: ProcessVideoResult = {
        "outcome": outcome,
        "video_id": video_id,
        "verification_run_id": run_id,
    }
    if error_code is not None:
        result["error_code"] = error_code
    return result
