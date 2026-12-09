"""Video submission workflow.

Order of operations (each step only runs if the previous one succeeded):

1. Size checks: empty file, configured byte limit.
2. Format checks: extension, declared Content-Type, magic bytes.
3. ffprobe (when available): decodes as video, duration within the limit.
4. Upload the original to object storage under a server-generated key.
5. Insert the `videos` row and its first `verification_runs` row in ONE database
   transaction.
6. If step 5 fails: roll back and delete the object uploaded in step 4.
7. Publish the background processing task (ids only), AFTER the commit, so the
   worker can always find the rows. The API does not wait for the task.
8. If step 7 fails: undo the whole submission - delete the rows (one
   transaction; the run goes with the video via ON DELETE CASCADE), then the
   object - and answer 503. Nothing is left looking "pending" while no task
   exists for it, and a client retry cannot create a duplicate.

PostgreSQL, object storage and Redis are separate systems, so this is not a
distributed transaction. The failure windows that remain:
- If a compensating delete in step 6 or 8 fails, or the process dies between
  steps 4 and 5, an orphaned object (no database row) remains. It is logged with
  the video id so a later reconciliation job can remove it. A row without its
  object cannot happen: rows are written after the upload and deleted before it.
- If the process dies between steps 5 and 7, or the row delete in step 8 fails,
  a `pending` run exists with no task. It is logged (step 8) for re-queueing; a
  transactional outbox would close this gap and is a candidate for later.
- A publish that times out may still reach Redis after step 8 removed the rows.
  The task then finds no run and does nothing (see app/worker/tasks.py).
"""

import logging
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import anyio
from fastapi import UploadFile

from app.core.config import Settings
from app.core.exceptions import (
    EmptyFileError,
    FileTooLargeError,
    MediaInspectionUnavailableError,
    QueueUnavailableError,
    StorageUnavailableError,
    SubmissionPersistenceError,
    VideoTooLongError,
)
from app.db.models import RunStatus, VerificationRun, Video, VideoStatus
from app.media.probe import MediaProber
from app.media.validation import SNIFF_BYTES, ValidatedUpload, validate_upload
from app.repositories.videos import VideoRepository
from app.services.task_queue import EnqueueError, TaskQueue
from app.storage.object_storage import ObjectStorage, StorageError

logger = logging.getLogger("app.videos")


@dataclass(frozen=True)
class SubmissionResult:
    video: Video
    run: VerificationRun
    task_id: str


def build_storage_key(video_id: uuid.UUID, extension: str, now: datetime) -> str:
    """Server-generated key: date prefix + video UUID. Never derived from the filename."""
    return f"videos/{now:%Y/%m/%d}/{video_id}{extension.lower()}"


def _file_size(fileobj: BinaryIO) -> int:
    fileobj.seek(0, os.SEEK_END)
    size = fileobj.tell()
    fileobj.seek(0)
    return size


def _mebibytes(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):g} MiB"


class VideoSubmissionService:
    def __init__(
        self,
        settings: Settings,
        storage: ObjectStorage,
        repository: VideoRepository,
        prober: MediaProber | None,
        task_queue: TaskQueue,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.repository = repository
        self.prober = prober
        self.task_queue = task_queue

    async def submit(self, upload: UploadFile, request_id: str) -> SubmissionResult:
        log_ctx = {"request_id": request_id}
        fileobj = upload.file

        # 1. Size
        size = _file_size(fileobj)
        if size == 0:
            raise EmptyFileError()
        if size > self.settings.video_max_bytes:
            raise FileTooLargeError(
                f"The video exceeds the {_mebibytes(self.settings.video_max_bytes)} size limit."
            )

        # 2. Format
        header = fileobj.read(SNIFF_BYTES)
        fileobj.seek(0)
        validated = validate_upload(upload.filename, upload.content_type, header)

        # 3. Decode check and duration
        duration = await self._probe_duration(fileobj, validated, log_ctx)
        if duration is not None and duration > self.settings.video_max_duration_seconds:
            raise VideoTooLongError(
                f"The video is {duration:.0f} s long; the limit is "
                f"{self.settings.video_max_duration_seconds:g} s."
            )

        # 4. Object storage
        video_id = uuid.uuid4()
        key = build_storage_key(video_id, validated.format.extension, datetime.now(UTC))
        fileobj.seek(0)
        try:
            await self.storage.upload_file(key, fileobj, validated.format.mime_type)
        except StorageError as exc:
            logger.error(
                "video upload to object storage failed",
                extra={**log_ctx, "video_id": str(video_id), "error_type": type(exc).__name__},
            )
            raise StorageUnavailableError() from exc

        # 5. Database (one transaction for the video and its first run)
        video = Video(
            id=video_id,
            original_filename=validated.display_filename,
            storage_key=key,
            mime_type=validated.format.mime_type,
            size_bytes=size,
            duration_seconds=duration,
            status=VideoStatus.UPLOADED,  # not processed: processing is a later phase
        )
        run = VerificationRun(video=video, status=RunStatus.PENDING)
        try:
            await self.repository.add_submission(video, run)
        except Exception as exc:
            logger.error(
                "saving video submission failed; removing uploaded object",
                extra={**log_ctx, "video_id": str(video_id), "error_type": type(exc).__name__},
            )
            # 6. Compensate
            await self._delete_orphan(key, video_id, log_ctx)
            raise SubmissionPersistenceError() from exc

        # 7. Queue the processing task (after the commit: the worker must find the rows)
        try:
            task_id = await self.task_queue.enqueue_video_processing(video.id, run.id)
        except EnqueueError as exc:
            logger.error(
                "queueing video processing failed; undoing the submission",
                extra={
                    **log_ctx,
                    "video_id": str(video.id),
                    "verification_run_id": str(run.id),
                    "error_type": type(exc).__name__,
                },
            )
            # 8. Compensate
            await self._undo_submission(video.id, run.id, key, log_ctx)
            raise QueueUnavailableError() from exc

        logger.info(
            "video submitted and queued",
            extra={
                **log_ctx,
                "video_id": str(video.id),
                "verification_run_id": str(run.id),
                "task_id": task_id,
                "size_bytes": size,
                "mime_type": video.mime_type,
                "duration_seconds": duration,
            },
        )
        return SubmissionResult(video=video, run=run, task_id=task_id)

    async def _probe_duration(
        self, fileobj: BinaryIO, validated: ValidatedUpload, log_ctx: dict[str, str]
    ) -> float | None:
        if self.prober is None:
            if self.settings.ffprobe_required:
                raise MediaInspectionUnavailableError()
            logger.warning(
                "ffprobe not available; accepting video without decode/duration check",
                extra=log_ctx,
            )
            return None

        # ffprobe needs a real path, and the upload may still be in memory, so it
        # reads a private temporary copy that is always deleted afterwards.
        fd, tmp_name = tempfile.mkstemp(
            prefix="satyalens-probe-", suffix=validated.format.extension
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as tmp:
                fileobj.seek(0)
                await anyio.to_thread.run_sync(shutil.copyfileobj, fileobj, tmp)
            result = await self.prober.probe(tmp_path)
        finally:
            fileobj.seek(0)
            tmp_path.unlink(missing_ok=True)

        if result.duration_seconds is None:
            logger.warning("video duration unknown; duration limit not enforced", extra=log_ctx)
        return result.duration_seconds

    async def _undo_submission(
        self, video_id: uuid.UUID, run_id: uuid.UUID, key: str, log_ctx: dict[str, str]
    ) -> None:
        try:
            await self.repository.delete_submission(video_id)
        except Exception as exc:
            # The row still references the object, so the object must stay too.
            logger.error(
                "could not remove unqueued submission; its run stays pending without a "
                "task and needs re-queueing or removal",
                extra={
                    **log_ctx,
                    "video_id": str(video_id),
                    "verification_run_id": str(run_id),
                    "error_type": type(exc).__name__,
                },
            )
            return
        await self._delete_orphan(key, video_id, log_ctx)

    async def _delete_orphan(self, key: str, video_id: uuid.UUID, log_ctx: dict[str, str]) -> None:
        try:
            await self.storage.delete_object(key)
        except StorageError as exc:
            # Server log only: the key lets an operator remove the orphan by hand.
            logger.error(
                "could not delete orphaned video object; manual cleanup needed",
                extra={
                    **log_ctx,
                    "video_id": str(video_id),
                    "storage_key": key,
                    "error_type": type(exc).__name__,
                },
            )
