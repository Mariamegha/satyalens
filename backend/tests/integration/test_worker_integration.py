"""Celery end to end against the REAL local Redis and PostgreSQL (opt-in).

A real worker runs in a thread (`celery.contrib.testing.worker.start_worker`) and
consumes a private queue on Redis databases 14/15, so it never takes messages
meant for a worker you may have running, and never leaves tasks in the normal
queue. Rows live in the throwaway `satyalens_it_*` database from conftest.py.
"""

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.db.models import RunStatus, VerificationRun, Video, VideoStatus
from app.db.session import create_db_engine
from app.services.task_queue import CeleryTaskQueue, EnqueueError
from app.worker.celery_app import create_celery_app

pytestmark = pytest.mark.integration

IT_BROKER_DB = 14
IT_RESULT_DB = 15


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
def worker_app(redis_settings: Settings) -> Iterator[Celery]:
    app = create_celery_app(redis_settings)
    app.conf.task_default_queue = f"satyalens-it-{uuid.uuid4().hex[:8]}"
    app.loader.import_default_modules()
    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=10):
        yield app
    app.control.purge()  # drop anything left in the private queue
    app.close()


def _publisher(redis_settings: Settings, worker_app: Celery) -> CeleryTaskQueue:
    app = create_celery_app(redis_settings, with_result_backend=False)
    app.conf.task_default_queue = worker_app.conf.task_default_queue
    return CeleryTaskQueue(app, timeout=5.0)


async def _create_submission(settings: Settings) -> tuple[uuid.UUID, uuid.UUID]:
    engine = create_db_engine(settings)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            video = Video(
                original_filename="it.mp4",
                storage_key=f"videos/it/{uuid.uuid4()}.mp4",
                mime_type="video/mp4",
                size_bytes=1,
                status=VideoStatus.UPLOADED,
            )
            run = VerificationRun(video=video, status=RunStatus.PENDING)
            session.add_all([video, run])
            await session.commit()
            return video.id, run.id
    finally:
        await engine.dispose()


async def _run_count(settings: Settings, video_id: uuid.UUID) -> int:
    engine = create_db_engine(settings)
    try:
        async with engine.connect() as conn:
            count = await conn.scalar(
                select(func.count())
                .select_from(VerificationRun)
                .where(VerificationRun.video_id == video_id)
            )
            return int(count or 0)
    finally:
        await engine.dispose()


def test_worker_consumes_task_from_real_redis(redis_settings: Settings, worker_app: Celery) -> None:
    video_id, run_id = asyncio.run(_create_submission(redis_settings))
    queue = _publisher(redis_settings, worker_app)

    task_id = asyncio.run(queue.enqueue_video_processing(video_id, run_id))
    result = worker_app.AsyncResult(task_id).get(timeout=30)

    assert result == {
        "outcome": "accepted",
        "video_id": str(video_id),
        "verification_run_id": str(run_id),
    }


def test_redelivered_task_creates_no_duplicate_runs(
    redis_settings: Settings, worker_app: Celery
) -> None:
    video_id, run_id = asyncio.run(_create_submission(redis_settings))
    queue = _publisher(redis_settings, worker_app)

    for _ in range(2):  # the same task twice, as after a redelivery
        task_id = asyncio.run(queue.enqueue_video_processing(video_id, run_id))
        assert worker_app.AsyncResult(task_id).get(timeout=30)["outcome"] == "accepted"

    assert asyncio.run(_run_count(redis_settings, video_id)) == 1


def test_task_for_unknown_run_is_a_no_op(redis_settings: Settings, worker_app: Celery) -> None:
    queue = _publisher(redis_settings, worker_app)
    task_id = asyncio.run(queue.enqueue_video_processing(uuid.uuid4(), uuid.uuid4()))
    assert worker_app.AsyncResult(task_id).get(timeout=30)["outcome"] == "not_found"


def test_publisher_check_against_real_redis(redis_settings: Settings, worker_app: Celery) -> None:
    asyncio.run(_publisher(redis_settings, worker_app).check())  # no EnqueueError


def test_publisher_against_wrong_port_raises(redis_settings: Settings) -> None:
    bad = redis_settings.model_copy(update={"redis_port": 1, "celery_publish_timeout": 1.0})
    queue = CeleryTaskQueue(create_celery_app(bad, with_result_backend=False), timeout=1.0)
    with pytest.raises(EnqueueError):
        asyncio.run(queue.enqueue_video_processing(uuid.uuid4(), uuid.uuid4()))
