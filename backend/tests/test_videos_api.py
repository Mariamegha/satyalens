"""Video submission and metadata API, with storage, database and ffprobe faked."""

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy.exc import OperationalError

from app.api.deps import get_video_repository
from app.core.config import Settings
from app.core.exceptions import InvalidVideoError, MediaInspectionUnavailableError
from app.db.models import VideoStatus
from app.main import create_app
from tests.fakes import (
    MP4_BYTES,
    TEST_S3_SECRET,
    WEBM_BYTES,
    FakeProber,
    FakeStorage,
    FakeTaskQueue,
    FakeVideoRepository,
)

URL = "/api/v1/videos"


class Harness:
    def __init__(
        self,
        app: FastAPI,
        storage: FakeStorage,
        repo: FakeVideoRepository,
        prober: FakeProber | None,
        queue: FakeTaskQueue,
    ) -> None:
        self.app = app
        self.storage = storage
        self.repo = repo
        self.prober = prober
        self.queue = queue


@contextmanager
def make_client(
    settings: Settings,
    storage: FakeStorage | None = None,
    repo: FakeVideoRepository | None = None,
    prober: FakeProber | None = None,
    no_prober: bool = False,
    queue: FakeTaskQueue | None = None,
) -> Iterator[tuple[TestClient, Harness]]:
    h = Harness(
        create_app(settings),
        storage or FakeStorage(),
        repo or FakeVideoRepository(),
        None if no_prober else (prober or FakeProber()),
        queue or FakeTaskQueue(),
    )
    h.app.dependency_overrides[get_video_repository] = lambda: h.repo
    with TestClient(h.app, raise_server_exceptions=False) as client:
        # After the lifespan ran: replace the real storage client, ffprobe and queue.
        h.app.state.storage = h.storage
        h.app.state.media_prober = h.prober
        h.app.state.task_queue = h.queue
        yield client, h


@pytest.fixture
def harness(settings: Settings) -> Iterator[tuple[TestClient, Harness]]:
    with make_client(settings) as pair:
        yield pair


def upload(
    client: TestClient,
    content: bytes = MP4_BYTES,
    filename: str = "clip.mp4",
    content_type: str = "video/mp4",
) -> Response:
    return client.post(URL, files={"file": (filename, content, content_type)})


def assert_error(response: Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error["request_id"] == response.headers["x-request-id"]


# ------------------------------------------------------------------ success


def test_submit_success(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    response = upload(client)

    assert response.status_code == 201, response.text
    body = response.json()
    video_id = uuid.UUID(body["video_id"])
    run_id = uuid.UUID(body["verification_run_id"])
    assert body["status"] == "uploaded"
    assert body["verification_status"] == "pending"
    assert response.headers["location"] == f"{URL}/{video_id}"
    # Internal details are never returned.
    assert "storage_key" not in response.text and "videos/" not in response.text

    video = h.repo.videos[video_id]
    assert video.original_filename == "clip.mp4"
    assert video.mime_type == "video/mp4"
    assert video.size_bytes == len(MP4_BYTES)
    assert video.duration_seconds == 12.5
    assert h.repo.runs[0].id == run_id and h.repo.runs[0].video_id == video_id

    # Stored under a server-generated key, with the exact bytes and canonical type.
    (key,) = h.storage.objects
    assert key.startswith("videos/") and key.endswith(f"/{video_id}.mp4")
    assert video.storage_key == key
    assert h.storage.objects[key] == (MP4_BYTES, "video/mp4")
    # Exactly one processing task, carrying only the ids.
    assert h.queue.enqueued == [(video_id, run_id)]
    # ffprobe saw the full file, from a temporary copy that is gone afterwards.
    assert h.prober is not None
    (probed_path, probed_bytes) = h.prober.calls[0]
    assert probed_bytes == MP4_BYTES
    assert not probed_path.exists()


def test_storage_key_never_uses_original_filename(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    response = upload(client, filename="../../etc/passwd evil name.mp4")

    assert response.status_code == 201
    (key,) = h.storage.objects
    assert "evil" not in key and ".." not in key
    video = h.repo.videos[uuid.UUID(response.json()["video_id"])]
    assert video.original_filename == "passwd evil name.mp4"  # directories stripped


def test_webm_with_generic_content_type_is_accepted(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    response = upload(client, WEBM_BYTES, "talk.WEBM", "application/octet-stream")

    assert response.status_code == 201
    (key,) = h.storage.objects
    assert key.endswith(".webm")
    assert h.storage.objects[key][1] == "video/webm"


def test_submit_without_ffprobe_accepts_without_duration(settings: Settings) -> None:
    with make_client(settings, no_prober=True) as (client, h):
        response = upload(client)

    assert response.status_code == 201
    video = next(iter(h.repo.videos.values()))
    assert video.duration_seconds is None


def test_submit_without_ffprobe_rejected_when_required(settings: Settings) -> None:
    strict = settings.model_copy(update={"ffprobe_required": True})
    with make_client(strict, no_prober=True) as (client, h):
        response = upload(client)

    assert_error(response, 503, "media_inspection_unavailable")
    assert h.storage.objects == {} and h.repo.videos == {}


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    ("filename", "content_type", "content"),
    [
        ("notes.txt", "text/plain", b"hello"),
        ("clip.avi", "video/x-msvideo", MP4_BYTES),
        ("noextension", "video/mp4", MP4_BYTES),
        ("clip.mp4", "image/png", MP4_BYTES),  # declared type contradicts extension
        ("clip.mp4", "video/webm", MP4_BYTES),
    ],
)
def test_unsupported_type_rejected(
    harness: tuple[TestClient, Harness], filename: str, content_type: str, content: bytes
) -> None:
    client, h = harness
    response = upload(client, content, filename, content_type)

    assert_error(response, 415, "unsupported_media_type")
    assert h.storage.objects == {} and h.repo.videos == {}


def test_content_not_matching_extension_rejected(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    # A WebM (or anything else) renamed to .mp4 fails the magic-byte check.
    response = upload(client, WEBM_BYTES, "clip.mp4", "video/mp4")

    assert_error(response, 422, "invalid_video")
    assert h.storage.objects == {}


def test_undecodable_video_rejected(settings: Settings) -> None:
    with make_client(settings, prober=FakeProber(error=InvalidVideoError("not a video"))) as (
        client,
        h,
    ):
        response = upload(client)

    assert_error(response, 422, "invalid_video")
    assert h.storage.objects == {} and h.repo.videos == {}


def test_ffprobe_failure_is_503(settings: Settings) -> None:
    with make_client(settings, prober=FakeProber(error=MediaInspectionUnavailableError())) as (
        client,
        h,
    ):
        response = upload(client)

    assert_error(response, 503, "media_inspection_unavailable")
    assert h.storage.objects == {}


def test_empty_upload_rejected(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    response = upload(client, b"")

    assert_error(response, 400, "empty_file")
    assert h.storage.objects == {} and h.repo.videos == {}


def test_file_over_size_limit_rejected(settings: Settings) -> None:
    small = settings.model_copy(update={"video_max_bytes": 100})
    with make_client(small) as (client, h):
        response = upload(client)  # ~280 bytes

    assert_error(response, 413, "payload_too_large")
    assert "MiB" in response.json()["error"]["message"]
    assert h.storage.objects == {} and h.repo.videos == {}


def test_request_body_over_limit_rejected_before_parsing(settings: Settings) -> None:
    small = settings.model_copy(update={"video_max_bytes": 1024})
    with make_client(small) as (client, h):
        # Bigger than the limit plus the 1 MiB multipart allowance: refused by the middleware.
        response = upload(client, MP4_BYTES + b"\x00" * (2 * 1024 * 1024))

    assert_error(response, 413, "payload_too_large")
    assert h.storage.objects == {}


def test_video_over_duration_limit_rejected(settings: Settings) -> None:
    with make_client(settings, prober=FakeProber(duration=181.0)) as (client, h):
        response = upload(client)

    assert_error(response, 422, "video_too_long")
    assert "180" in response.json()["error"]["message"]
    assert h.storage.objects == {} and h.repo.videos == {}


def test_unknown_duration_is_accepted(settings: Settings) -> None:
    with make_client(settings, prober=FakeProber(duration=None)) as (client, h):
        response = upload(client)

    assert response.status_code == 201
    assert next(iter(h.repo.videos.values())).duration_seconds is None


def test_missing_file_field_is_validation_error(harness: tuple[TestClient, Harness]) -> None:
    client, _ = harness
    response = client.post(URL, data={"other": "x"})

    assert_error(response, 422, "validation_error")
    assert response.json()["error"]["details"][0]["loc"] == ["body", "file"]


def test_non_multipart_body_is_validation_error(harness: tuple[TestClient, Harness]) -> None:
    client, _ = harness
    response = client.post(URL, json={"file": "x"})

    assert_error(response, 422, "validation_error")


# ------------------------------------------------------------------ failure handling


def test_storage_failure_creates_no_record(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        make_client(settings, storage=FakeStorage(fail_upload=True)) as (client, h),
        caplog.at_level(logging.ERROR, logger="app.videos"),
    ):
        response = client.post(
            URL,
            files={"file": ("clip.mp4", MP4_BYTES, "video/mp4")},
            headers={"X-Request-ID": "req-storage-1"},
        )

    assert_error(response, 503, "storage_unavailable")
    assert h.repo.videos == {} and h.repo.runs == []
    record = next(r for r in caplog.records if r.name == "app.videos")
    assert getattr(record, "request_id", None) == "req-storage-1"
    assert TEST_S3_SECRET not in caplog.text


def test_database_failure_deletes_uploaded_object(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    db_error = OperationalError("INSERT ...", {}, Exception("password=hunter2 host=db.internal"))
    with (
        make_client(settings, repo=FakeVideoRepository(fail_add=db_error)) as (client, h),
        caplog.at_level(logging.ERROR, logger="app.videos"),
    ):
        response = upload(client)

    assert_error(response, 500, "submission_failed")
    assert h.storage.objects == {}  # compensating delete ran
    assert len(h.storage.deleted) == 1 and h.storage.deleted[0].startswith("videos/")
    for leaked in ("hunter2", "db.internal", "INSERT"):
        assert leaked not in response.text
        assert leaked not in caplog.text


def test_database_failure_with_failed_cleanup_logs_orphan(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        make_client(
            settings,
            storage=FakeStorage(fail_delete=True),
            repo=FakeVideoRepository(fail_add=RuntimeError("db down")),
        ) as (client, h),
        caplog.at_level(logging.ERROR, logger="app.videos"),
    ):
        response = upload(client)

    assert_error(response, 500, "submission_failed")
    orphan = next(r for r in caplog.records if "orphaned" in r.getMessage())
    (key,) = h.storage.objects
    assert getattr(orphan, "storage_key", None) == key  # in server logs only
    assert key not in response.text


# ------------------------------------------------------------------ task queue


def test_rejected_uploads_enqueue_nothing(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    upload(client, b"")
    upload(client, b"hello", "notes.txt", "text/plain")
    assert h.queue.enqueued == []


def test_storage_or_database_failure_enqueues_nothing(settings: Settings) -> None:
    with make_client(settings, storage=FakeStorage(fail_upload=True)) as (client, h):
        assert upload(client).status_code == 503
        assert h.queue.enqueued == []
    with make_client(settings, repo=FakeVideoRepository(fail_add=RuntimeError("db"))) as (
        client,
        h,
    ):
        assert upload(client).status_code == 500
        assert h.queue.enqueued == []


def test_enqueue_failure_undoes_the_whole_submission(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        make_client(settings, queue=FakeTaskQueue(fail_enqueue=True)) as (client, h),
        caplog.at_level(logging.ERROR, logger="app.videos"),
    ):
        response = upload(client)
        listing = client.get(URL).json()

    assert_error(response, 503, "queue_unavailable")
    # Nothing is left looking "pending" without a task: rows and object are gone.
    assert h.repo.videos == {} and h.repo.runs == []
    assert len(h.repo.deleted) == 1
    assert h.storage.objects == {} and len(h.storage.deleted) == 1
    assert listing["total"] == 0
    assert "OperationalError" not in response.text  # internal error type stays in the log
    assert any(getattr(r, "error_type", None) == "EnqueueError" for r in caplog.records)


def test_enqueue_failure_with_failed_row_delete_keeps_row_and_object(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        make_client(
            settings,
            queue=FakeTaskQueue(fail_enqueue=True),
            repo=FakeVideoRepository(fail_delete=RuntimeError("db down")),
        ) as (client, h),
        caplog.at_level(logging.ERROR, logger="app.videos"),
    ):
        response = upload(client)

    assert_error(response, 503, "queue_unavailable")
    # The row could not be removed, so its object must stay (no row without object).
    (video,) = h.repo.videos.values()
    assert video.storage_key in h.storage.objects and h.storage.deleted == []
    stale = next(r for r in caplog.records if "re-queueing" in r.getMessage())
    assert getattr(stale, "verification_run_id", None) == str(h.repo.runs[0].id)


def test_enqueue_failure_with_failed_object_delete_logs_orphan(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        make_client(
            settings,
            queue=FakeTaskQueue(fail_enqueue=True),
            storage=FakeStorage(fail_delete=True),
        ) as (client, h),
        caplog.at_level(logging.ERROR, logger="app.videos"),
    ):
        response = upload(client)

    assert_error(response, 503, "queue_unavailable")
    assert h.repo.videos == {}
    assert any("orphaned" in r.getMessage() for r in caplog.records)


def test_submit_does_not_wait_for_processing(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    body = upload(client).json()
    # The task was only queued: statuses are still the initial ones.
    assert body["status"] == "uploaded" and body["verification_status"] == "pending"
    detail = client.get(f"{URL}/{body['video_id']}").json()
    assert detail["latest_verification_run"]["status"] == "pending"


# ------------------------------------------------------------------ retrieval


def test_get_video_after_submit(harness: tuple[TestClient, Harness]) -> None:
    client, _ = harness
    created = upload(client).json()

    response = client.get(f"{URL}/{created['video_id']}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == created["video_id"]
    assert body["status"] == "uploaded"
    assert body["original_filename"] == "clip.mp4"
    assert body["size_bytes"] == len(MP4_BYTES)
    run = body["latest_verification_run"]
    assert run["id"] == created["verification_run_id"]
    assert run["status"] == "pending"
    assert run["verdict"] is None and run["started_at"] is None and run["completed_at"] is None
    assert "storage_key" not in body


def test_get_unknown_video_is_404(harness: tuple[TestClient, Harness]) -> None:
    client, _ = harness
    response = client.get(f"{URL}/{uuid.uuid4()}")

    assert_error(response, 404, "not_found")
    assert response.json()["error"]["message"] == "Video not found."


@pytest.mark.parametrize("bad_id", ["not-a-uuid", "123", "00000000-0000-0000-0000-00000000000g"])
def test_get_invalid_uuid_is_422(harness: tuple[TestClient, Harness], bad_id: str) -> None:
    client, _ = harness
    response = client.get(f"{URL}/{bad_id}")

    assert_error(response, 422, "validation_error")
    assert response.json()["error"]["details"][0]["loc"] == ["path", "video_id"]
    assert bad_id not in response.text  # input is not echoed


def test_list_pagination_newest_first(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    base = datetime(2026, 12, 1, tzinfo=UTC)
    seeded = [h.repo.seed_video(base + timedelta(minutes=i)) for i in range(5)]
    newest_first = [str(v.id) for v in reversed(seeded)]

    page1 = client.get(URL, params={"limit": 2}).json()
    page2 = client.get(URL, params={"limit": 2, "offset": 2}).json()
    page3 = client.get(URL, params={"limit": 2, "offset": 4}).json()

    assert page1["total"] == 5 and page1["limit"] == 2 and page1["offset"] == 0
    ids = [item["id"] for page in (page1, page2, page3) for item in page["items"]]
    assert ids == newest_first
    assert len(page3["items"]) == 1
    assert all("storage_key" not in item for item in page1["items"])


def test_list_empty(harness: tuple[TestClient, Harness]) -> None:
    client, _ = harness
    assert client.get(URL).json() == {"items": [], "total": 0, "limit": 20, "offset": 0}


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"limit": "abc"}])
def test_list_invalid_pagination_is_422(
    harness: tuple[TestClient, Harness], params: dict[str, int | str]
) -> None:
    client, _ = harness
    assert_error(client.get(URL, params=params), 422, "validation_error")


# ------------------------------------------------------------------ media metadata (F1.1)


def test_detail_media_is_null_until_inspected(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    video = h.repo.seed_video(datetime(2026, 12, 1, tzinfo=UTC))
    body = client.get(f"{URL}/{video.id}").json()
    assert body["media"] is None
    assert body["latest_verification_run"]["summary"] is None


def test_detail_includes_inspected_media(harness: tuple[TestClient, Harness]) -> None:
    client, h = harness
    inspected_at = datetime(2026, 12, 2, tzinfo=UTC)
    video = h.repo.seed_video(
        datetime(2026, 12, 1, tzinfo=UTC),
        container_format="matroska,webm",
        width=160,
        height=120,
        video_codec="vp9",
        frame_rate=29.97,
        has_audio=False,
        audio_codec=None,
        media_inspected_at=inspected_at,
        status=VideoStatus.PROCESSING,
    )

    body = client.get(f"{URL}/{video.id}").json()

    assert body["status"] == "processing"
    assert body["media"] == {
        "container_format": "matroska,webm",
        "width": 160,
        "height": 120,
        "video_codec": "vp9",
        "frame_rate": 29.97,
        "has_audio": False,
        "audio_codec": None,
        "inspected_at": "2026-12-02T00:00:00Z",
    }
    # The list stays compact: no media block there.
    assert "media" not in client.get(URL).json()["items"][0]
