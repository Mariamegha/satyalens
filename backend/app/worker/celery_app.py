"""Celery application factory.

Broker and result backend URLs are built from settings (`REDIS_*`), never
hardcoded. Messages are JSON only: tasks receive small values (IDs), never video
bytes or pickled objects.
"""

from celery import Celery

from app.core.config import Settings
from app.worker.names import DEFAULT_QUEUE

# Explicit task registration: the worker imports exactly these modules at startup.
TASK_MODULES = ["app.worker.tasks"]


def create_celery_app(settings: Settings, *, with_result_backend: bool = True) -> Celery:
    """Build a Celery app. Creating it opens no connection.

    `with_result_backend=False` is for publishers that never read results (the
    API). With a Redis result backend Celery subscribes to each task's result
    channel at publish time, and when Redis is down that subscription retries
    for about a minute. Without a backend, publishing fails within the
    publish retry policy instead. The worker keeps the backend, so results can
    still be inspected (`AsyncResult(task_id)`).
    """
    app = Celery(
        "satyalens",
        broker=settings.celery_broker_url,
        backend=settings.celery_result_backend if with_result_backend else None,
        include=TASK_MODULES,
        set_as_current=False,  # several apps can coexist (API, worker, tests)
    )
    connect_timeout = settings.celery_publish_timeout
    app.conf.update(
        # Serialization: JSON only, so no code can be smuggled in through messages.
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        task_default_queue=DEFAULT_QUEUE,
        # Reliability: acknowledge a message only after the task finished, and give
        # it back to the queue if the worker dies mid-task. Tasks must therefore be
        # idempotent (they are: see tasks.py).
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,  # long tasks: do not hoard messages
        task_track_started=True,
        result_expires=settings.celery_result_expires,
        # Publishing from the API must fail fast when Redis is down, so an upload
        # gets a clear 503 instead of hanging.
        broker_connection_timeout=connect_timeout,
        broker_connection_retry_on_startup=True,  # the worker waits for Redis
        broker_transport_options={"socket_connect_timeout": connect_timeout},
        redis_socket_connect_timeout=connect_timeout,
        task_publish_retry_policy={
            "max_retries": 2,
            "interval_start": 0,
            "interval_step": 0.5,
            "interval_max": 1,
        },
        # Logging is configured by app.core.logging (see main.py), not by Celery.
        worker_hijack_root_logger=False,
    )
    return app
