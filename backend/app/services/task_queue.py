"""Publishing background tasks from the API.

The API depends on the small `TaskQueue` interface, not on Celery, so unit tests
use an in-memory fake. `CeleryTaskQueue` publishes by task *name*: the API never
imports or runs task code, and never waits for a task to finish.
"""

import logging
import uuid
from collections.abc import Callable
from typing import Protocol, TypeVar

import anyio
from celery import Celery

from app.worker.names import PROCESS_VIDEO_TASK, process_video_task_id

logger = logging.getLogger("app.queue")
T = TypeVar("T")


class EnqueueError(Exception):
    """A task could not be published. The message never includes broker URLs."""


class TaskQueue(Protocol):
    async def enqueue_video_processing(
        self, video_id: uuid.UUID, verification_run_id: uuid.UUID
    ) -> str:
        """Publish the processing task; return its task id. Raise EnqueueError on failure."""
        ...

    async def check(self) -> None:
        """Raise EnqueueError unless the broker is reachable."""
        ...


class CeleryTaskQueue:
    def __init__(self, celery_app: Celery, timeout: float) -> None:
        self.celery_app = celery_app
        self.timeout = timeout

    async def enqueue_video_processing(
        self, video_id: uuid.UUID, verification_run_id: uuid.UUID
    ) -> str:
        task_id = process_video_task_id(str(verification_run_id))

        def _publish() -> str:
            # Only ids travel through Redis; the worker loads everything else.
            result = self.celery_app.send_task(
                PROCESS_VIDEO_TASK,
                args=[str(video_id), str(verification_run_id)],
                task_id=task_id,
            )
            return str(result.id)

        return await self._run("publish", _publish)

    async def check(self) -> None:
        def _ping() -> None:
            with self.celery_app.connection_for_write() as conn:
                conn.ensure_connection(max_retries=0)  # one attempt: a health probe

        await self._run("check", _ping)

    async def _run(self, operation: str, func: Callable[[], T]) -> T:
        try:
            # On timeout the thread is abandoned, not killed: a publish that was
            # merely slow may still land. The worker tolerates that (it finds no
            # run if the API rolled the submission back) - see tasks.py.
            with anyio.fail_after(self.timeout):
                return await anyio.to_thread.run_sync(func, abandon_on_cancel=True)
        except Exception as exc:
            raise EnqueueError(f"task queue {operation} failed ({type(exc).__name__})") from exc
