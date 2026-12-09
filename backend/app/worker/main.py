"""Celery worker entry point. Only the worker process imports this module.

Run from `backend/` (Windows needs the single-process `solo` pool):
    celery -A app.worker.main worker --loglevel=INFO --pool=solo
"""

from typing import Any

from celery import signals

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.worker.celery_app import create_celery_app

settings = get_settings()
celery_app = create_celery_app(settings)


@signals.setup_logging.connect
def _configure_logging(**_: Any) -> None:
    # Connecting this signal stops Celery from installing its own handlers, so the
    # worker logs the same JSON lines (with secrets excluded) as the API.
    configure_logging(settings.log_level, json_format=settings.log_json)
