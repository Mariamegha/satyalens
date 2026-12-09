"""End-to-end video submission against the REAL local services (opt-in).

Needs the docker-compose PostgreSQL and SILO object storage (credentials from the
repo-root `.env`), plus ffmpeg/ffprobe on PATH to make and inspect a tiny real
video. Every object it uploads is deleted again; the database is the throwaway
`satyalens_it_*` database from conftest.py.
"""

import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.storage.object_storage import S3ObjectStorage
from app.worker.celery_app import create_celery_app

pytestmark = pytest.mark.integration

URL = "/api/v1/videos"


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not on PATH")
    path = tmp_path_factory.mktemp("media") / "sample.mp4"
    subprocess.run(  # noqa: S603 - fixed argv
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=160x120:rate=10",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(path),
        ],
        check=True,
        timeout=60,
    )
    return path


@pytest.fixture
def storage_client(migrated_settings: Settings) -> S3ObjectStorage:
    storage = S3ObjectStorage.from_settings(migrated_settings)
    try:
        storage._client.head_bucket(Bucket=storage.bucket)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"object storage not reachable ({type(exc).__name__})")
    return storage


@pytest.fixture
def api_settings(migrated_settings: Settings) -> Iterator[Settings]:
    """Real services, but tasks go to Redis DB 14 (purged afterwards), never to the
    queue a running development worker consumes."""
    settings = migrated_settings.model_copy(update={"celery_broker_db": 14})
    yield settings
    app = create_celery_app(settings, with_result_backend=False)
    try:
        app.control.purge()
    finally:
        app.close()


@pytest.fixture
def client(api_settings: Settings, storage_client: S3ObjectStorage) -> Iterator[TestClient]:
    with TestClient(create_app(api_settings), raise_server_exceptions=False) as c:
        yield c


def _object_exists(storage: S3ObjectStorage, key: str) -> bool:
    try:
        storage._client.head_object(Bucket=storage.bucket, Key=key)
    except ClientError:
        return False
    return True


def _storage_key(settings: Settings, video_id: str) -> str:
    import asyncio

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    async def fetch() -> str:
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.connect() as conn:
                result = await conn.execute(
                    sa.text("SELECT storage_key FROM videos WHERE id = :id"),
                    {"id": uuid.UUID(video_id)},
                )
                return str(result.scalar_one())
        finally:
            await engine.dispose()

    return asyncio.run(fetch())


def test_readiness_with_real_services(client: TestClient) -> None:
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json()["checks"] == {
        "database": "ok",
        "object_storage": "ok",
        "task_queue": "ok",
    }


def test_submit_retrieve_and_list_real_video(
    client: TestClient,
    sample_video: Path,
    storage_client: S3ObjectStorage,
    migrated_settings: Settings,
) -> None:
    with sample_video.open("rb") as fh:
        response = client.post(URL, files={"file": ("sample clip.mp4", fh, "video/mp4")})
    assert response.status_code == 201, response.text
    created = response.json()
    key = _storage_key(migrated_settings, created["video_id"])
    try:
        assert created["status"] == "uploaded"
        assert created["verification_status"] == "pending"
        assert _object_exists(storage_client, key)

        detail = client.get(f"{URL}/{created['video_id']}").json()
        assert detail["original_filename"] == "sample clip.mp4"
        assert detail["mime_type"] == "video/mp4"
        assert detail["size_bytes"] == sample_video.stat().st_size
        assert detail["duration_seconds"] == pytest.approx(2.0, abs=0.2)  # real ffprobe
        assert detail["latest_verification_run"]["id"] == created["verification_run_id"]
        assert detail["latest_verification_run"]["status"] == "pending"

        listing = client.get(URL, params={"limit": 100}).json()
        assert created["video_id"] in [item["id"] for item in listing["items"]]

        assert client.get(f"{URL}/{uuid.uuid4()}").status_code == 404
    finally:
        storage_client._client.delete_object(Bucket=storage_client.bucket, Key=key)


def test_real_ffprobe_rejects_fake_mp4(client: TestClient) -> None:
    # Valid magic bytes, but not a decodable video: rejected before any upload.
    fake = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 512
    response = client.post(URL, files={"file": ("fake.mp4", fake, "video/mp4")})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_video"


def test_database_failure_removes_real_object(
    api_settings: Settings,
    sample_video: Path,
    storage_client: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.repositories import videos as repo_module

    uploaded: list[str] = []
    original_upload = S3ObjectStorage.upload_file

    async def recording_upload(self: S3ObjectStorage, key: str, fileobj, content_type):  # type: ignore[no-untyped-def]
        uploaded.append(key)
        await original_upload(self, key, fileobj, content_type)

    async def failing_add(self, video, run):  # type: ignore[no-untyped-def]
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(S3ObjectStorage, "upload_file", recording_upload)
    monkeypatch.setattr(repo_module.SqlVideoRepository, "add_submission", failing_add)

    with (
        TestClient(create_app(api_settings), raise_server_exceptions=False) as client,
        sample_video.open("rb") as fh,
    ):
        response = client.post(URL, files={"file": ("x.mp4", fh, "video/mp4")})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "submission_failed"
    (key,) = uploaded
    assert not _object_exists(storage_client, key)  # compensating delete really ran
