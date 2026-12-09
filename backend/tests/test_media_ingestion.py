"""Media inspection service and the ingestion step: no Redis, PostgreSQL or ffprobe."""

import tempfile
import uuid
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.exceptions import (
    FileTooLargeError,
    InvalidVideoError,
    MediaInspectionUnavailableError,
    StoredVideoMismatchError,
    StoredVideoMissingError,
    VideoTooLongError,
)
from app.media.metadata import MediaMetadata
from app.services.media_inspection import TEMP_PREFIX, MediaInspectionService
from app.storage.object_storage import StorageError
from app.worker.ingestion import ingest_video
from tests.fakes import (
    MP4_BYTES,
    FakeProber,
    FakeProcessingRepository,
    FakeStorage,
    sample_metadata,
)

KEY = "videos/2026/12/09/0b9f.mp4"
VIDEO_ID, RUN_ID = uuid.uuid4(), uuid.uuid4()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def temp_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Send the service's temp dirs here, so tests can prove they are removed."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def leftovers(root: Path) -> list[Path]:
    return [p for p in root.iterdir() if p.name.startswith(TEMP_PREFIX)]


def make_service(
    settings: Settings,
    content: bytes | None = MP4_BYTES,
    prober: FakeProber | None = None,
    storage: FakeStorage | None = None,
    no_prober: bool = False,
) -> tuple[MediaInspectionService, FakeStorage, FakeProber | None]:
    storage = storage or FakeStorage()
    if content is not None:
        storage.objects[KEY] = (content, "video/mp4")
    prober = None if no_prober else (prober or FakeProber())
    return MediaInspectionService(settings, storage, prober), storage, prober


# ------------------------------------------------------------------ inspection service


@pytest.mark.anyio
async def test_inspects_a_private_copy_and_removes_it(settings: Settings, temp_root: Path) -> None:
    service, storage, prober = make_service(settings)

    metadata = await service.inspect_stored_video(KEY, len(MP4_BYTES))

    assert metadata == sample_metadata()
    assert prober is not None
    (probed_path, probed_bytes) = prober.calls[0]
    assert probed_bytes == MP4_BYTES  # ffprobe saw exactly the stored object
    assert probed_path.name == "video.mp4"  # never a user-supplied name
    assert not probed_path.exists() and leftovers(temp_root) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("setup", "error"),
    [
        ({"prober": FakeProber(error=InvalidVideoError("bad"))}, InvalidVideoError),
        (
            {"prober": FakeProber(error=MediaInspectionUnavailableError())},
            MediaInspectionUnavailableError,
        ),
        ({"prober": FakeProber(duration=181.0)}, VideoTooLongError),
        ({"content": None}, StoredVideoMissingError),
        ({"storage": FakeStorage(fail_download=True)}, StorageError),
    ],
)
async def test_failures_still_remove_the_temp_copy(
    settings: Settings, temp_root: Path, setup: dict[str, object], error: type[Exception]
) -> None:
    service, _, _ = make_service(settings, **setup)  # type: ignore[arg-type]
    with pytest.raises(error):
        await service.inspect_stored_video(KEY, len(MP4_BYTES))
    assert leftovers(temp_root) == []


@pytest.mark.anyio
async def test_size_limit_is_enforced_on_the_stored_object(
    settings: Settings, temp_root: Path
) -> None:
    small = settings.model_copy(update={"video_max_bytes": 100})
    service, _, prober = make_service(small)
    with pytest.raises(FileTooLargeError, match="MiB"):
        await service.inspect_stored_video(KEY, len(MP4_BYTES))
    assert prober is not None and prober.calls == []  # not probed at all
    assert leftovers(temp_root) == []


@pytest.mark.anyio
async def test_stored_object_must_match_recorded_size(settings: Settings, temp_root: Path) -> None:
    service, _, prober = make_service(settings)
    with pytest.raises(StoredVideoMismatchError):
        await service.inspect_stored_video(KEY, len(MP4_BYTES) + 1)
    assert prober is not None and prober.calls == []


@pytest.mark.anyio
async def test_unknown_duration_passes_the_limit(settings: Settings, temp_root: Path) -> None:
    service, _, _ = make_service(settings, prober=FakeProber(duration=None))
    assert (await service.inspect_stored_video(KEY, len(MP4_BYTES))).duration_seconds is None


@pytest.mark.anyio
async def test_missing_ffprobe_is_temporary_not_a_rejection(
    settings: Settings, temp_root: Path
) -> None:
    service, storage, _ = make_service(settings, no_prober=True)
    with pytest.raises(MediaInspectionUnavailableError):
        await service.inspect_stored_video(KEY, len(MP4_BYTES))
    assert storage.downloads == []  # nothing downloaded for nothing


# ------------------------------------------------------------------ ingestion step


async def ingest(repo: FakeProcessingRepository, service: MediaInspectionService) -> object:
    return await ingest_video(
        VIDEO_ID, RUN_ID, repository=repo, inspector=service, log_ctx={"task_id": "t"}
    )


@pytest.mark.anyio
async def test_ingestion_success_records_metadata_once(settings: Settings, temp_root: Path) -> None:
    repo = FakeProcessingRepository(storage_key=KEY)
    service, _, _ = make_service(settings)

    result = await ingest(repo, service)

    assert result.outcome == "inspected"  # type: ignore[attr-defined]
    assert repo.inspected == [sample_metadata()]
    assert repo.rejected == [] and repo.attempt_failures == []


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["not_found", "already_finished", "already_inspected"])
async def test_ingestion_skips_without_touching_storage(settings: Settings, outcome: str) -> None:
    repo = FakeProcessingRepository(outcome=outcome, storage_key=KEY)  # type: ignore[arg-type]
    service, storage, prober = make_service(settings)

    result = await ingest(repo, service)

    assert result.outcome == outcome  # type: ignore[attr-defined]
    assert storage.downloads == [] and prober is not None and prober.calls == []
    assert repo.inspected == [] and repo.rejected == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("setup", "code"),
    [
        (
            {"prober": FakeProber(error=InvalidVideoError("The file contains no video stream."))},
            "invalid_video",
        ),
        ({"prober": FakeProber(duration=500.0)}, "video_too_long"),
        ({"content": None}, "stored_video_missing"),
    ],
)
async def test_ingestion_rejects_unusable_video(
    settings: Settings, temp_root: Path, setup: dict[str, object], code: str
) -> None:
    repo = FakeProcessingRepository(storage_key=KEY)
    service, _, _ = make_service(settings, **setup)  # type: ignore[arg-type]

    result = await ingest(repo, service)

    assert result.outcome == "rejected" and result.error_code == code  # type: ignore[attr-defined]
    ((stored_code, message),) = repo.rejected
    assert stored_code == code and message  # safe, user-readable reason
    assert repo.inspected == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("setup", "error_type"),
    [
        ({"storage": FakeStorage(fail_download=True)}, "storage_unavailable"),
        (
            {"prober": FakeProber(error=MediaInspectionUnavailableError())},
            "media_inspection_unavailable",
        ),
    ],
)
async def test_ingestion_records_transient_failure_and_reraises(
    settings: Settings, temp_root: Path, setup: dict[str, object], error_type: str
) -> None:
    repo = FakeProcessingRepository(storage_key=KEY)
    service, _, _ = make_service(settings, **setup)  # type: ignore[arg-type]

    with pytest.raises((StorageError, MediaInspectionUnavailableError)):
        await ingest(repo, service)

    assert repo.attempt_failures == [error_type]
    assert repo.rejected == [] and repo.inspected == []  # not the video's fault


@pytest.mark.anyio
async def test_transient_failure_is_reraised_even_if_recording_it_fails(
    settings: Settings, temp_root: Path
) -> None:
    repo = FakeProcessingRepository(storage_key=KEY, fail_record_attempt=True)
    service, _, _ = make_service(settings, storage=FakeStorage(fail_download=True))
    with pytest.raises(StorageError):
        await ingest(repo, service)


def test_metadata_type_is_frozen() -> None:
    meta: MediaMetadata = sample_metadata()
    with pytest.raises(AttributeError):
        meta.width = 1  # type: ignore[misc]
