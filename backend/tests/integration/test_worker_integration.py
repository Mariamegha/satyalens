"""Worker end to end against the REAL local Redis, PostgreSQL, SILO and ffprobe (opt-in).

A real Celery worker runs in a thread (`celery.contrib.testing.worker`) and
consumes a private queue on Redis databases 14/15, so it never takes messages
meant for a worker you may have running. Rows live in the throwaway
`satyalens_it_*` database (conftest.py). Videos are tiny clips generated with
ffmpeg, uploaded under `it-tests/` and deleted again in every case.
"""

import asyncio
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    AgentRun,
    AgentRunStatus,
    RunStatus,
    VerificationRun,
    Video,
    VideoStatus,
)
from app.db.session import create_db_engine
from app.repositories.processing import MEDIA_INSPECTION, SqlProcessingRepository
from app.services.media_inspection import TEMP_PREFIX
from app.services.task_queue import CeleryTaskQueue, EnqueueError
from app.storage.object_storage import S3ObjectStorage
from app.worker.celery_app import create_celery_app

pytestmark = pytest.mark.integration

IT_BROKER_DB = 14
IT_RESULT_DB = 15
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 512


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def redis_settings(migrated_settings: Settings) -> Settings:
    settings = migrated_settings.model_copy(
        update={"celery_broker_db": IT_BROKER_DB, "celery_result_db": IT_RESULT_DB}
    )
    probe = create_celery_app(settings, with_result_backend=False)
    try:
        with probe.connection_for_write() as conn:
            conn.ensure_connection(max_retries=0)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"Redis not reachable for integration tests ({type(exc).__name__})")
    finally:
        probe.close()
    return settings


@pytest.fixture(scope="module")
def storage(redis_settings: Settings) -> S3ObjectStorage:
    storage = S3ObjectStorage.from_settings(redis_settings)
    try:
        storage._client.head_bucket(Bucket=storage.bucket)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"object storage not reachable ({type(exc).__name__})")
    return storage


@pytest.fixture(scope="module")
def clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not on PATH")
    out = tmp_path_factory.mktemp("clips")
    commands = {
        "av.mp4": [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        ],
        "silent.webm": [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=30000/1001",
            "-c:v", "libvpx-vp9", "-b:v", "100k",
        ],
    }  # fmt: skip
    for name, args in commands.items():
        subprocess.run(  # noqa: S603 - fixed argv
            [ffmpeg, "-v", "error", "-y", *args, str(out / name)], check=True, timeout=120
        )
    return {name: out / name for name in commands}


@pytest.fixture(scope="module")
def worker_app(redis_settings: Settings, storage: S3ObjectStorage) -> Iterator[Celery]:
    app = create_celery_app(redis_settings)
    app.conf.task_default_queue = f"satyalens-it-{uuid.uuid4().hex[:8]}"
    app.loader.import_default_modules()
    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=10):
        yield app
    app.control.purge()
    app.close()


@pytest.fixture
def uploaded(storage: S3ObjectStorage) -> Iterator[list[str]]:
    """Keys uploaded by a test; all deleted afterwards, whatever happened."""
    keys: list[str] = []
    yield keys
    for key in keys:
        storage._client.delete_object(Bucket=storage.bucket, Key=key)


# ------------------------------------------------------------------ helpers


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _create_submission(
    settings: Settings, key: str, size: int
) -> tuple[uuid.UUID, uuid.UUID]:
    engine = create_db_engine(settings)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            video = Video(
                original_filename="it.mp4",
                storage_key=key,
                mime_type="video/mp4",
                size_bytes=size,
                status=VideoStatus.UPLOADED,
            )
            run = VerificationRun(video=video, status=RunStatus.PENDING)
            session.add_all([video, run])
            await session.commit()
            return video.id, run.id
    finally:
        await engine.dispose()


async def _load(
    settings: Settings, video_id: uuid.UUID
) -> tuple[Video, VerificationRun, list[AgentRun]]:
    engine = create_db_engine(settings)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            video = (await session.scalars(select(Video).where(Video.id == video_id))).one()
            run = (
                await session.scalars(
                    select(VerificationRun).where(VerificationRun.video_id == video_id)
                )
            ).one()  # exactly one run: the worker never creates runs
            agents = list(
                (
                    await session.scalars(
                        select(AgentRun)
                        .where(AgentRun.verification_run_id == run.id)
                        .order_by(AgentRun.attempt)
                    )
                ).all()
            )
            return video, run, agents
    finally:
        await engine.dispose()


def _submit(
    settings: Settings, storage: S3ObjectStorage, uploaded: list[str], data: bytes, ext: str
) -> tuple[uuid.UUID, uuid.UUID]:
    key = f"it-tests/{uuid.uuid4()}{ext}"
    storage._client.put_object(Bucket=storage.bucket, Key=key, Body=data)
    uploaded.append(key)
    ids: tuple[uuid.UUID, uuid.UUID] = _run(_create_submission(settings, key, len(data)))
    return ids


def _process(
    worker_app: Celery, settings: Settings, video_id: uuid.UUID, run_id: uuid.UUID
) -> dict[str, Any]:
    publisher = create_celery_app(settings, with_result_backend=False)
    publisher.conf.task_default_queue = worker_app.conf.task_default_queue
    queue = CeleryTaskQueue(publisher, timeout=5.0)
    task_id = _run(queue.enqueue_video_processing(video_id, run_id))
    async_result = worker_app.AsyncResult(task_id)
    result: dict[str, Any] = async_result.get(timeout=60)
    # Task ids are deterministic per run: drop the stored result so a later
    # delivery of the same task is awaited instead of reading this one.
    async_result.forget()
    return result


def _temp_leftovers() -> set[str]:
    return {p.name for p in Path(tempfile.gettempdir()).glob(f"{TEMP_PREFIX}*")}


# ------------------------------------------------------------------ worker end to end


def test_worker_inspects_video_with_audio_and_stores_metadata(
    redis_settings: Settings,
    storage: S3ObjectStorage,
    worker_app: Celery,
    clips: dict[str, Path],
    uploaded: list[str],
) -> None:
    before = _temp_leftovers()
    video_id, run_id = _submit(
        redis_settings, storage, uploaded, clips["av.mp4"].read_bytes(), ".mp4"
    )

    result = _process(worker_app, redis_settings, video_id, run_id)

    assert result["outcome"] == "inspected"
    video, run, agents = _run(_load(redis_settings, video_id))
    assert (video.width, video.height) == (320, 240)
    assert video.video_codec == "h264" and video.frame_rate == 25.0
    assert video.has_audio is True and video.audio_codec == "aac"
    assert video.container_format == "mov,mp4,m4a,3gp,3g2,mj2"
    assert video.duration_seconds == pytest.approx(2.0, abs=0.1)
    assert video.media_inspected_at is not None
    # The pipeline continues after this step: no verdict, run still in progress.
    assert video.status == VideoStatus.PROCESSING
    assert run.status == RunStatus.RUNNING and run.started_at is not None
    assert run.verdict is None and run.completed_at is None
    (agent,) = agents
    assert agent.agent_name == MEDIA_INSPECTION and agent.attempt == 1
    assert agent.status == AgentRunStatus.SUCCEEDED and agent.completed_at is not None
    assert agent.output_metadata["width"] == 320 and agent.error_type is None
    assert _temp_leftovers() <= before  # the worker's temp copy is gone


def test_worker_handles_video_without_audio(
    redis_settings: Settings,
    storage: S3ObjectStorage,
    worker_app: Celery,
    clips: dict[str, Path],
    uploaded: list[str],
) -> None:
    data = clips["silent.webm"].read_bytes()
    video_id, run_id = _submit(redis_settings, storage, uploaded, data, ".webm")

    assert _process(worker_app, redis_settings, video_id, run_id)["outcome"] == "inspected"

    video, _, _ = _run(_load(redis_settings, video_id))
    assert video.has_audio is False and video.audio_codec is None
    assert video.video_codec == "vp9" and video.frame_rate == pytest.approx(29.97)
    assert video.container_format == "matroska,webm"


def test_redelivery_does_not_duplicate_work_or_records(
    redis_settings: Settings,
    storage: S3ObjectStorage,
    worker_app: Celery,
    clips: dict[str, Path],
    uploaded: list[str],
) -> None:
    video_id, run_id = _submit(
        redis_settings, storage, uploaded, clips["av.mp4"].read_bytes(), ".mp4"
    )

    first = _process(worker_app, redis_settings, video_id, run_id)
    first_video, _, _ = _run(_load(redis_settings, video_id))
    second = _process(worker_app, redis_settings, video_id, run_id)

    assert (first["outcome"], second["outcome"]) == ("inspected", "already_inspected")
    video, run, agents = _run(_load(redis_settings, video_id))
    assert len(agents) == 1  # no second attempt row
    assert video.media_inspected_at == first_video.media_inspected_at  # not rewritten
    assert run.status == RunStatus.RUNNING


def test_unreadable_video_is_rejected_and_run_failed(
    redis_settings: Settings, storage: S3ObjectStorage, worker_app: Celery, uploaded: list[str]
) -> None:
    # Valid MP4 magic bytes (it passed upload validation) but not a decodable video.
    video_id, run_id = _submit(redis_settings, storage, uploaded, FAKE_MP4, ".mp4")

    result = _process(worker_app, redis_settings, video_id, run_id)

    assert result == {
        "outcome": "rejected",
        "video_id": str(video_id),
        "verification_run_id": str(run_id),
        "error_code": "invalid_video",
    }
    video, run, (agent,) = _run(_load(redis_settings, video_id))
    assert video.status == VideoStatus.FAILED and video.media_inspected_at is None
    assert video.width is None
    assert run.status == RunStatus.FAILED and run.completed_at is not None
    assert run.summary == "The file could not be read as a video."
    assert agent.status == AgentRunStatus.FAILED and agent.error_type == "invalid_video"

    # A finished run is never reprocessed.
    assert _process(worker_app, redis_settings, video_id, run_id)["outcome"] == "already_finished"


def test_missing_stored_object_is_rejected(redis_settings: Settings, worker_app: Celery) -> None:
    video_id, run_id = _run(_create_submission(redis_settings, f"it-tests/{uuid.uuid4()}.mp4", 10))
    result = _process(worker_app, redis_settings, video_id, run_id)
    assert result["error_code"] == "stored_video_missing"
    _, run, _ = _run(_load(redis_settings, video_id))
    assert run.status == RunStatus.FAILED


def test_task_for_unknown_run_is_a_no_op(redis_settings: Settings, worker_app: Celery) -> None:
    result = _process(worker_app, redis_settings, uuid.uuid4(), uuid.uuid4())
    assert result["outcome"] == "not_found"


# ------------------------------------------------------------------ repository on real PostgreSQL


async def _repo_call(settings: Settings, name: str, *args: Any) -> Any:
    engine = create_db_engine(settings)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            return await getattr(SqlProcessingRepository(session), name)(*args)
    finally:
        await engine.dispose()


def test_retry_attempts_are_separate_rows_and_give_up_closes_everything(
    redis_settings: Settings,
) -> None:
    video_id, run_id = _run(_create_submission(redis_settings, f"it-tests/{uuid.uuid4()}.mp4", 10))

    first = _run(_repo_call(redis_settings, "claim_media_inspection", video_id, run_id))
    _run(_repo_call(redis_settings, "record_attempt_failed", first, "storage_unavailable"))
    second = _run(_repo_call(redis_settings, "claim_media_inspection", video_id, run_id))
    assert (first.attempt, second.attempt) == (1, 2)

    _run(
        _repo_call(
            redis_settings,
            "record_processing_abandoned",
            video_id,
            run_id,
            "processing_unavailable",
            "Processing could not be completed.",
        )
    )
    video, run, agents = _run(_load(redis_settings, video_id))
    assert [(a.attempt, a.status, a.error_type) for a in agents] == [
        (1, AgentRunStatus.FAILED, "storage_unavailable"),
        (2, AgentRunStatus.FAILED, "processing_unavailable"),
    ]
    assert run.status == RunStatus.FAILED and run.completed_at is not None
    assert video.status == VideoStatus.FAILED
    # Closing again is a no-op on a finished run.
    _run(_repo_call(redis_settings, "record_processing_abandoned", video_id, run_id, "x", "y"))
    assert _run(_load(redis_settings, video_id))[1].summary == "Processing could not be completed."


def test_concurrent_claims_are_serialised(redis_settings: Settings) -> None:
    video_id, run_id = _run(_create_submission(redis_settings, f"it-tests/{uuid.uuid4()}.mp4", 10))

    async def both() -> list[Any]:
        return list(
            await asyncio.gather(
                _repo_call(redis_settings, "claim_media_inspection", video_id, run_id),
                _repo_call(redis_settings, "claim_media_inspection", video_id, run_id),
            )
        )

    claims = _run(both())
    # Row locks serialise the claims: distinct attempt numbers, never a unique-key clash.
    assert sorted(c.attempt for c in claims) == [1, 2]


async def _count_runs(settings: Settings, video_id: uuid.UUID) -> int:
    engine = create_db_engine(settings)
    try:
        async with engine.connect() as conn:
            n = await conn.scalar(
                select(func.count())
                .select_from(VerificationRun)
                .where(VerificationRun.video_id == video_id)
            )
            return int(n or 0)
    finally:
        await engine.dispose()


def test_publisher_against_wrong_port_raises(redis_settings: Settings) -> None:
    bad = redis_settings.model_copy(update={"redis_port": 1, "celery_publish_timeout": 1.0})
    queue = CeleryTaskQueue(create_celery_app(bad, with_result_backend=False), timeout=1.0)
    with pytest.raises(EnqueueError):
        _run(queue.enqueue_video_processing(uuid.uuid4(), uuid.uuid4()))
