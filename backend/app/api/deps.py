"""Shared FastAPI dependencies."""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.session import get_db_session
from app.media.probe import MediaProber
from app.repositories.videos import SqlVideoRepository, VideoRepository
from app.services.task_queue import TaskQueue
from app.storage.object_storage import ObjectStorage


def get_app_settings(request: Request) -> Settings:
    """The settings this app instance was built with (see `create_app`)."""
    settings: Settings = request.app.state.settings
    return settings


def get_storage(request: Request) -> ObjectStorage:
    storage: ObjectStorage | None = getattr(request.app.state, "storage", None)
    if storage is None:
        raise RuntimeError("Object storage is not initialised; the app lifespan has not run.")
    return storage


def get_task_queue(request: Request) -> TaskQueue:
    queue: TaskQueue | None = getattr(request.app.state, "task_queue", None)
    if queue is None:
        raise RuntimeError("Task queue is not initialised; the app lifespan has not run.")
    return queue


def get_media_prober(request: Request) -> MediaProber | None:
    """ffprobe wrapper, or None when ffprobe is not installed."""
    prober: MediaProber | None = getattr(request.app.state, "media_prober", None)
    return prober


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
DbSessionDep = Annotated[AsyncSession, Depends(get_db_session)]
StorageDep = Annotated[ObjectStorage, Depends(get_storage)]
MediaProberDep = Annotated[MediaProber | None, Depends(get_media_prober)]
TaskQueueDep = Annotated[TaskQueue, Depends(get_task_queue)]


def get_video_repository(session: DbSessionDep) -> VideoRepository:
    return SqlVideoRepository(session)


VideoRepositoryDep = Annotated[VideoRepository, Depends(get_video_repository)]
