"""Media ingestion step of the pipeline (F1.1): claim, inspect, record.

Pure orchestration over two interfaces, a processing repository (database) and
the media inspection service (storage + ffprobe), so it is unit-tested with
fakes. The Celery task in tasks.py wires in the real implementations.

Outcomes:
- inspected: metadata stored; the run continues with later steps.
- rejected: the stored video is unusable (unreadable, no video stream, too long,
  too large, missing or altered); the run and video are FAILED with a safe reason.
- already_inspected / already_finished / not_found: nothing to do (idempotency).
Transient errors (storage, ffprobe or database unavailable) are recorded on the
attempt and re-raised, so the task retries them.
"""

import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal, Protocol

from app.core.exceptions import (
    AppError,
    FileTooLargeError,
    InvalidVideoError,
    MediaInspectionUnavailableError,
    StoredVideoMismatchError,
    StoredVideoMissingError,
    VideoTooLongError,
)
from app.media.metadata import MediaMetadata
from app.repositories.processing import Claim
from app.storage.object_storage import StorageError

logger = logging.getLogger("app.worker")

IngestionOutcome = Literal[
    "inspected", "rejected", "already_inspected", "already_finished", "not_found"
]

# The video itself is the problem: retrying cannot help.
REJECTION_ERRORS: tuple[type[AppError], ...] = (
    InvalidVideoError,
    FileTooLargeError,
    VideoTooLongError,
    StoredVideoMissingError,
    StoredVideoMismatchError,
)
# Infrastructure is the problem: worth retrying.
TRANSIENT_MEDIA_ERRORS: tuple[type[Exception], ...] = (
    StorageError,
    MediaInspectionUnavailableError,
)


class ProcessingRepository(Protocol):
    async def claim_media_inspection(self, video_id: uuid.UUID, run_id: uuid.UUID) -> Claim: ...

    async def record_media_inspected(self, claim: Claim, metadata: MediaMetadata) -> None: ...

    async def record_media_rejected(self, claim: Claim, error_code: str, message: str) -> None: ...

    async def record_attempt_failed(self, claim: Claim, error_type: str) -> None: ...

    async def record_processing_abandoned(
        self, video_id: uuid.UUID, run_id: uuid.UUID, error_type: str, message: str
    ) -> None: ...


class MediaInspector(Protocol):
    async def inspect_stored_video(self, storage_key: str, expected_size: int) -> MediaMetadata: ...


@dataclass(frozen=True)
class IngestionResult:
    outcome: IngestionOutcome
    error_code: str | None = None
    metadata: MediaMetadata | None = None


def transient_error_type(exc: BaseException) -> str:
    if isinstance(exc, MediaInspectionUnavailableError):
        return exc.code
    if isinstance(exc, StorageError):
        return "storage_unavailable"
    return type(exc).__name__


async def ingest_video(
    video_id: uuid.UUID,
    run_id: uuid.UUID,
    *,
    repository: ProcessingRepository,
    inspector: MediaInspector,
    log_ctx: dict[str, object],
) -> IngestionResult:
    claim = await repository.claim_media_inspection(video_id, run_id)
    if claim.outcome != "claimed":
        return IngestionResult(claim.outcome)
    log_ctx = {**log_ctx, "agent_attempt": claim.attempt}

    try:
        metadata = await inspector.inspect_stored_video(claim.storage_key, claim.size_bytes)
    except REJECTION_ERRORS as exc:
        await repository.record_media_rejected(claim, exc.code, exc.message)
        logger.warning(
            "media inspection rejected the video", extra={**log_ctx, "error_code": exc.code}
        )
        return IngestionResult("rejected", error_code=exc.code)
    except TRANSIENT_MEDIA_ERRORS as exc:
        error_type = transient_error_type(exc)
        logger.warning(
            "media inspection failed temporarily", extra={**log_ctx, "error_type": error_type}
        )
        # Best effort: if the database is the problem too, the retry still happens.
        with suppress(Exception):
            await repository.record_attempt_failed(claim, error_type)
        raise

    await repository.record_media_inspected(claim, metadata)
    # Technical metadata only: no file name, path, contents or container tags.
    logger.info(
        "media inspected",
        extra={
            **log_ctx,
            "container_format": metadata.container_format,
            "duration_seconds": metadata.duration_seconds,
            "width": metadata.width,
            "height": metadata.height,
            "video_codec": metadata.video_codec,
            "has_audio": metadata.has_audio,
        },
    )
    return IngestionResult("inspected", metadata=metadata)
