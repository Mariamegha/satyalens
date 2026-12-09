"""Celery app, task and publisher: no Redis, PostgreSQL, storage or ffprobe needed.

Tasks run eagerly (`Task.apply`): in this process, without a broker. The task's
database/storage/ffprobe work (`run_ingestion`) and its give-up hook
(`mark_abandoned`) are replaced by in-memory fakes; the ingestion logic itself is
tested in test_media_ingestion.py and against real services in the integration
tests.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from celery import Celery
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.core.exceptions import MediaInspectionUnavailableError
from app.services.task_queue import CeleryTaskQueue, EnqueueError
from app.storage.object_storage import StorageError
from app.worker import tasks
from app.worker.celery_app import create_celery_app
from app.worker.ingestion import IngestionOutcome, IngestionResult
from app.worker.names import DEFAULT_QUEUE, PROCESS_VIDEO_TASK, process_video_task_id

VIDEO_ID = str(uuid.uuid4())
RUN_ID = str(uuid.uuid4())


class FakeIngestion:
    """Replaces tasks.run_ingestion; raises `error` for the first `fail_times` calls."""

    def __init__(
        self,
        outcome: IngestionOutcome = "inspected",
        error_code: str | None = None,
        fail_times: int = 0,
        error: Exception | None = None,
    ) -> None:
        self.outcome = outcome
        self.error_code = error_code
        self.fail_times = fail_times
        self.error = error or OperationalError("SELECT", {}, Exception("password=hunter2"))
        self.calls: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.abandoned: list[tuple[uuid.UUID, uuid.UUID, str, str]] = []

    async def __call__(
        self, video_id: uuid.UUID, run_id: uuid.UUID, log_ctx: dict[str, object]
    ) -> IngestionResult:
        self.calls.append((video_id, run_id))
        if len(self.calls) <= self.fail_times:
            raise self.error
        return IngestionResult(self.outcome, error_code=self.error_code)

    async def abandon(
        self, video_id: uuid.UUID, run_id: uuid.UUID, error_type: str, message: str
    ) -> None:
        self.abandoned.append((video_id, run_id, error_type, message))


@pytest.fixture
def ingestion(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> Iterator[FakeIngestion]:
    fake = FakeIngestion()
    monkeypatch.setattr(tasks, "run_ingestion", fake)
    monkeypatch.setattr(tasks, "mark_abandoned", fake.abandon)
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)  # never read the real .env
    # Eager retries would otherwise sleep through the exponential backoff.
    monkeypatch.setattr(tasks.process_video, "retry_backoff", False)
    yield fake


def run_task(*args: Any) -> Any:
    return tasks.process_video.apply(args=args)


# ------------------------------------------------------------------ app and registration


def test_task_is_registered_explicitly(settings: Settings) -> None:
    app = create_celery_app(settings)
    app.loader.import_default_modules()  # what the worker does at startup

    assert PROCESS_VIDEO_TASK in app.tasks
    task = app.tasks[PROCESS_VIDEO_TASK]
    assert task.acks_late and task.reject_on_worker_lost
    assert task.max_retries == tasks.MAX_RETRIES


def test_celery_config_is_json_only_and_reliable(settings: Settings) -> None:
    conf = create_celery_app(settings).conf
    assert conf.task_serializer == "json" and conf.accept_content == ["json"]
    assert conf.result_serializer == "json"
    assert conf.task_default_queue == DEFAULT_QUEUE
    assert conf.task_acks_late and conf.task_reject_on_worker_lost
    assert conf.worker_prefetch_multiplier == 1
    assert conf.broker_url == "redis://127.0.0.1:1/0"
    assert conf.result_backend == "redis://127.0.0.1:1/1"


def test_publisher_app_has_no_result_backend(settings: Settings) -> None:
    app = create_celery_app(settings, with_result_backend=False)
    assert not app.conf.result_backend


def test_creating_the_app_opens_no_connection(settings: Settings) -> None:
    # Port 1: any connection attempt would fail; creation must not try.
    app = create_celery_app(settings)
    assert isinstance(app, Celery)


# ------------------------------------------------------------------ redis URLs


def test_redis_url_without_password(settings: Settings) -> None:
    assert settings.redis_url(3) == "redis://127.0.0.1:1/3"


def test_redis_url_quotes_password_and_hides_it_from_repr() -> None:
    s = Settings(_env_file=None, redis_password=SecretStr("p@ss:/word"))
    assert s.celery_broker_url == "redis://:p%40ss%3A%2Fword@localhost:6379/0"
    assert "p@ss" not in repr(s) and "p%40ss" not in repr(s)


def test_redis_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_HOST", "redis")
    monkeypatch.setenv("REDIS_PORT", "6380")
    s = Settings(_env_file=None)
    assert s.celery_broker_url == "redis://redis:6380/0"
    assert s.celery_result_backend == "redis://redis:6380/1"


# ------------------------------------------------------------------ task behaviour


def test_task_success_returns_outcome_with_ids_only(ingestion: FakeIngestion) -> None:
    result = run_task(VIDEO_ID, RUN_ID)

    assert result.successful()
    assert result.get() == {
        "outcome": "inspected",
        "video_id": VIDEO_ID,
        "verification_run_id": RUN_ID,
    }
    assert ingestion.calls == [(uuid.UUID(VIDEO_ID), uuid.UUID(RUN_ID))]
    assert ingestion.abandoned == []


def test_rejected_video_is_a_successful_task_with_error_code(ingestion: FakeIngestion) -> None:
    # The task did its job (it judged the video); no retry, no traceback.
    ingestion.outcome, ingestion.error_code = "rejected", "invalid_video"
    result = run_task(VIDEO_ID, RUN_ID)

    assert result.successful()
    assert result.get()["outcome"] == "rejected"
    assert result.get()["error_code"] == "invalid_video"
    assert len(ingestion.calls) == 1 and ingestion.abandoned == []


@pytest.mark.parametrize("outcome", ["already_inspected", "already_finished", "not_found"])
def test_repeat_deliveries_are_no_ops(ingestion: FakeIngestion, outcome: IngestionOutcome) -> None:
    ingestion.outcome = outcome
    first = run_task(VIDEO_ID, RUN_ID).get()
    second = run_task(VIDEO_ID, RUN_ID).get()
    assert first == second and first["outcome"] == outcome


@pytest.mark.parametrize(
    ("video_id", "run_id"), [("nope", RUN_ID), (VIDEO_ID, "12"), (None, RUN_ID)]
)
def test_task_rejects_invalid_ids_without_work_or_retry(
    ingestion: FakeIngestion, video_id: Any, run_id: Any
) -> None:
    assert run_task(video_id, run_id).get()["outcome"] == "invalid_arguments"
    assert ingestion.calls == [] and ingestion.abandoned == []


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT", {}, Exception("password=hunter2")),
        StorageError("object storage download failed (EndpointConnectionError)"),
        MediaInspectionUnavailableError(),
        ConnectionResetError(),
    ],
)
def test_task_retries_transient_errors(ingestion: FakeIngestion, error: Exception) -> None:
    ingestion.fail_times, ingestion.error = 2, error
    result = run_task(VIDEO_ID, RUN_ID)

    assert result.successful()
    assert result.get()["outcome"] == "inspected"
    assert len(ingestion.calls) == 3
    assert ingestion.abandoned == []


def test_task_gives_up_after_max_retries_and_closes_the_run(ingestion: FakeIngestion) -> None:
    ingestion.fail_times = 100
    result = run_task(VIDEO_ID, RUN_ID)

    assert result.failed()
    assert isinstance(result.result, tasks.TransientTaskError)
    assert "hunter2" not in str(result.result) and "hunter2" not in str(result.traceback)
    assert len(ingestion.calls) == tasks.MAX_RETRIES + 1
    ((vid, rid, error_type, message),) = ingestion.abandoned
    assert (str(vid), str(rid)) == (VIDEO_ID, RUN_ID)
    assert error_type == "processing_unavailable" and message == tasks.ABANDONED_MESSAGE


def test_task_does_not_retry_unexpected_errors_but_closes_the_run(
    ingestion: FakeIngestion,
) -> None:
    ingestion.fail_times, ingestion.error = 100, ValueError("bug")
    result = run_task(VIDEO_ID, RUN_ID)

    assert result.failed()
    assert len(ingestion.calls) == 1
    assert [a[2] for a in ingestion.abandoned] == ["internal_error"]


def test_give_up_hook_survives_database_outage(
    ingestion: FakeIngestion, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(*args: Any) -> None:
        raise ConnectionRefusedError("db.internal refused")

    monkeypatch.setattr(tasks, "mark_abandoned", broken)
    ingestion.fail_times, ingestion.error = 100, ValueError("bug")
    with caplog.at_level("ERROR", logger="app.worker"):
        result = run_task(VIDEO_ID, RUN_ID)
    assert result.failed()
    assert "could not mark the run failed" in caplog.text
    assert "db.internal" not in caplog.text


def test_task_logs_do_not_contain_error_details(
    ingestion: FakeIngestion, caplog: pytest.LogCaptureFixture
) -> None:
    ingestion.fail_times = 1
    # All loggers, including Celery's own retry/failure logging (celery.app.trace).
    with caplog.at_level("INFO"):
        run_task(VIDEO_ID, RUN_ID)
    assert "hunter2" not in caplog.text
    assert any(r.name.startswith("celery") and "Retry" in r.getMessage() for r in caplog.records)
    retry_log = next(r for r in caplog.records if "will retry" in r.getMessage())
    assert getattr(retry_log, "error_type", None) == "OperationalError"
    assert getattr(retry_log, "verification_run_id", None) == RUN_ID


# ------------------------------------------------------------------ publisher


class RecordingCelery:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.sent: list[dict[str, Any]] = []

    def send_task(self, name: str, args: list[str], task_id: str) -> Any:
        if self.error:
            raise self.error
        self.sent.append({"name": name, "args": args, "task_id": task_id})
        return type("Result", (), {"id": task_id})()


@pytest.mark.anyio
async def test_publisher_sends_only_ids_by_task_name() -> None:
    fake = RecordingCelery()
    queue = CeleryTaskQueue(fake, timeout=1.0)  # type: ignore[arg-type]
    vid, rid = uuid.uuid4(), uuid.uuid4()

    task_id = await queue.enqueue_video_processing(vid, rid)

    assert fake.sent == [
        {"name": PROCESS_VIDEO_TASK, "args": [str(vid), str(rid)], "task_id": task_id}
    ]
    assert task_id == process_video_task_id(str(rid))


@pytest.mark.anyio
async def test_publisher_errors_hide_details() -> None:
    queue = CeleryTaskQueue(
        RecordingCelery(ConnectionError("redis://:secret@internal-host:6379")),  # type: ignore[arg-type]
        timeout=1.0,
    )
    with pytest.raises(EnqueueError) as info:
        await queue.enqueue_video_processing(uuid.uuid4(), uuid.uuid4())
    assert "secret" not in str(info.value) and "internal-host" not in str(info.value)
    assert "ConnectionError" in str(info.value)


@pytest.mark.anyio
async def test_real_publisher_fails_fast_when_redis_is_down(settings: Settings) -> None:
    """No mocks: the real Celery publisher against 127.0.0.1:1."""
    app = create_celery_app(settings, with_result_backend=False)
    queue = CeleryTaskQueue(app, timeout=settings.celery_publish_timeout)
    with pytest.raises(EnqueueError):
        await queue.enqueue_video_processing(uuid.uuid4(), uuid.uuid4())
    with pytest.raises(EnqueueError):
        await queue.check()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
