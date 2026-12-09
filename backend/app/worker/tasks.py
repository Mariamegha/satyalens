"""Celery tasks.

`process_video` is the entry point of the verification pipeline. In this phase it
is a deliberately small placeholder: it checks that the verification run exists,
logs, and returns. Media processing (audio, frames, ASR, OCR, ...) arrives in
later phases, so it changes no statuses: the video stays `uploaded` and the run
`pending`.

Retry safety: the task only reads the database and never creates verification
runs (the API creates exactly one per submission and passes its id), so running
it twice, or after a redelivery, has the same effect as running it once.
"""

import asyncio
import logging
import uuid
from typing import Any, Literal, TypedDict

from celery import Task, shared_task
from sqlalchemy import select
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings, get_settings
from app.db.models import RunStatus, VerificationRun
from app.worker.names import PROCESS_VIDEO_TASK

logger = logging.getLogger("app.worker")

Outcome = Literal["accepted", "already_finished", "not_found", "invalid_arguments"]
TERMINAL_RUN_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})

# Transient failures worth retrying (database/network unavailable). Anything else
# is a bug or bad data: retrying would only repeat it.
RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    OperationalError,
    InterfaceError,
    ConnectionError,
    TimeoutError,
    OSError,
)
MAX_RETRIES = 5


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


async def lookup_run_status(
    settings: Settings, video_id: uuid.UUID, run_id: uuid.UUID
) -> RunStatus | None:
    """Status of the run, or None if it does not exist for this video.

    A fresh NullPool engine per call: each task runs its own event loop
    (`asyncio.run`), and pooled asyncpg connections cannot cross event loops.
    """
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={
            "timeout": settings.db_connect_timeout,
            "server_settings": {"application_name": "satyalens-worker"},
        },
    )
    try:
        async with engine.connect() as conn:
            status = await conn.scalar(
                select(VerificationRun.status).where(
                    VerificationRun.id == run_id, VerificationRun.video_id == video_id
                )
            )
    finally:
        await engine.dispose()
    return RunStatus(status) if status is not None else None


@shared_task(
    bind=True,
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
    self: Task[Any, Any], video_id: str, verification_run_id: str
) -> ProcessVideoResult:
    log_ctx = {
        "task_id": self.request.id,
        "attempt": self.request.retries + 1,
        "video_id": video_id,
        "verification_run_id": verification_run_id,
    }
    try:
        vid = uuid.UUID(video_id)
        rid = uuid.UUID(verification_run_id)
    except (ValueError, TypeError, AttributeError):
        logger.error("process_video called with invalid ids; not retrying", extra=log_ctx)
        return _result("invalid_arguments", video_id, verification_run_id)

    try:
        status = asyncio.run(lookup_run_status(get_settings(), vid, rid))
    except RETRYABLE_ERRORS as exc:
        logger.warning(
            "process_video: database unavailable; will retry",
            extra={**log_ctx, "error_type": type(exc).__name__},
        )
        # `from None`: the original message must not reach Celery's logs or results.
        # autoretry_for schedules the retry with backoff.
        raise TransientTaskError(f"database unavailable ({type(exc).__name__})") from None

    if status is None:
        # e.g. the API rolled the submission back after an ambiguous publish failure.
        logger.warning("process_video: verification run not found; nothing to do", extra=log_ctx)
        return _result("not_found", video_id, verification_run_id)
    if status in TERMINAL_RUN_STATUSES:
        logger.info(
            "process_video: run already finished; skipping",
            extra={**log_ctx, "run_status": status.value},
        )
        return _result("already_finished", video_id, verification_run_id)

    # Placeholder: the processing pipeline is implemented in later phases.
    logger.info(
        "process_video: accepted (placeholder; no processing yet)",
        extra={**log_ctx, "run_status": status.value},
    )
    return _result("accepted", video_id, verification_run_id)


def _result(outcome: Outcome, video_id: str, run_id: str) -> ProcessVideoResult:
    return {"outcome": outcome, "video_id": video_id, "verification_run_id": run_id}
