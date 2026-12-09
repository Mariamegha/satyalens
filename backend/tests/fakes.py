"""Test doubles: database session, object storage, video repository, ffprobe."""

import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO

from app.db.models import RunStatus, VerificationRun, Video, VideoStatus
from app.media.probe import ProbeResult
from app.services.task_queue import EnqueueError
from app.storage.object_storage import StorageError

# Secrets used in test settings; tests assert they never leak into responses or logs.
TEST_DB_PASSWORD = "test-only-password"
TEST_S3_SECRET = "test-only-s3-secret"

# Smallest headers that pass the magic-byte check (not playable videos).
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 256
WEBM_BYTES = b"\x1a\x45\xdf\xa3" + b"\x00" * 256


class FakeSession:
    """Stands in for AsyncSession: records lifecycle, controls `execute` outcome."""

    def __init__(self, error: BaseException | None = None, delay: float = 0.0) -> None:
        self.error = error
        self.delay = delay
        self.executed: list[str] = []
        self.entered = False
        self.closed = False

    async def __aenter__(self) -> "FakeSession":
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.closed = True

    async def execute(self, statement: Any) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        self.executed.append(str(statement))


class FakeSessionFactory:
    """Stands in for async_sessionmaker: hands out FakeSessions and remembers them."""

    def __init__(self, **session_kwargs: Any) -> None:
        self.session_kwargs = session_kwargs
        self.sessions: list[FakeSession] = []

    def __call__(self) -> FakeSession:
        session = FakeSession(**self.session_kwargs)
        self.sessions.append(session)
        return session


class FakeStorage:
    """In-memory ObjectStorage with switchable failures."""

    def __init__(
        self,
        fail_upload: bool = False,
        fail_delete: bool = False,
        fail_check: bool = False,
    ) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.deleted: list[str] = []
        self.fail_upload = fail_upload
        self.fail_delete = fail_delete
        self.fail_check = fail_check

    async def upload_file(self, key: str, fileobj: BinaryIO, content_type: str) -> None:
        if self.fail_upload:
            raise StorageError("object storage upload failed (EndpointConnectionError)")
        self.objects[key] = (fileobj.read(), content_type)

    async def delete_object(self, key: str) -> None:
        if self.fail_delete:
            raise StorageError("object storage delete failed (EndpointConnectionError)")
        self.objects.pop(key, None)
        self.deleted.append(key)

    async def check(self) -> None:
        if self.fail_check:
            raise StorageError("object storage check failed (EndpointConnectionError)")


class FakeVideoRepository:
    """In-memory VideoRepository that fills in what PostgreSQL would (ids, timestamps)."""

    def __init__(
        self,
        fail_add: BaseException | None = None,
        fail_delete: BaseException | None = None,
    ) -> None:
        self.videos: dict[uuid.UUID, Video] = {}
        self.runs: list[VerificationRun] = []
        self.fail_add = fail_add
        self.fail_delete = fail_delete
        self.deleted: list[uuid.UUID] = []

    async def add_submission(self, video: Video, run: VerificationRun) -> None:
        if self.fail_add is not None:
            raise self.fail_add
        now = datetime.now(UTC)
        video.created_at = video.updated_at = now
        run.id = run.id or uuid.uuid4()
        run.video_id = video.id
        run.created_at = now
        self.videos[video.id] = video
        self.runs.append(run)

    async def delete_submission(self, video_id: uuid.UUID) -> None:
        if self.fail_delete is not None:
            raise self.fail_delete
        self.videos.pop(video_id, None)
        self.runs = [r for r in self.runs if r.video_id != video_id]  # ON DELETE CASCADE
        self.deleted.append(video_id)

    def seed_video(self, created_at: datetime, **overrides: Any) -> Video:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "original_filename": "clip.mp4",
            "storage_key": f"videos/{uuid.uuid4()}.mp4",
            "mime_type": "video/mp4",
            "size_bytes": 1000,
            "duration_seconds": 12.5,
            "status": VideoStatus.UPLOADED,
            "created_at": created_at,
            "updated_at": created_at,
        }
        values.update(overrides)
        video = Video(**values)
        self.videos[video.id] = video
        run = VerificationRun(
            id=uuid.uuid4(), video_id=video.id, status=RunStatus.PENDING, created_at=created_at
        )
        self.runs.append(run)
        return video

    async def get_video(self, video_id: uuid.UUID) -> Video | None:
        return self.videos.get(video_id)

    async def get_latest_run(self, video_id: uuid.UUID) -> VerificationRun | None:
        runs = [r for r in self.runs if r.video_id == video_id]
        return max(runs, key=lambda r: (r.created_at, str(r.id)), default=None)

    async def list_videos(self, limit: int, offset: int) -> tuple[Sequence[Video], int]:
        ordered = sorted(
            self.videos.values(), key=lambda v: (v.created_at, str(v.id)), reverse=True
        )
        return ordered[offset : offset + limit], len(ordered)


class FakeProber:
    """MediaProber stand-in; records what file it was asked to inspect."""

    def __init__(self, duration: float | None = 12.5, error: BaseException | None = None) -> None:
        self.duration = duration
        self.error = error
        self.calls: list[tuple[Path, bytes]] = []

    async def probe(self, path: Path) -> ProbeResult:
        self.calls.append((path, path.read_bytes()))
        if self.error is not None:
            raise self.error
        return ProbeResult(duration_seconds=self.duration, format_name="mov,mp4,m4a,3gp,3g2,mj2")


class FakeTaskQueue:
    """TaskQueue stand-in: records published tasks instead of talking to Redis."""

    def __init__(self, fail_enqueue: bool = False, fail_check: bool = False) -> None:
        self.enqueued: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.fail_enqueue = fail_enqueue
        self.fail_check = fail_check

    async def enqueue_video_processing(
        self, video_id: uuid.UUID, verification_run_id: uuid.UUID
    ) -> str:
        if self.fail_enqueue:
            raise EnqueueError("task queue publish failed (OperationalError)")
        self.enqueued.append((video_id, verification_run_id))
        return f"process-video-{verification_run_id}"

    async def check(self) -> None:
        if self.fail_check:
            raise EnqueueError("task queue check failed (OperationalError)")
