"""Video persistence behind a small interface, so services and routes can be tested
without PostgreSQL (tests use an in-memory fake with the same methods)."""

import uuid
from collections.abc import Sequence
from typing import Protocol

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import VerificationRun, Video


class VideoRepository(Protocol):
    async def add_submission(self, video: Video, run: VerificationRun) -> None:
        """Persist a new video and its first run atomically (one transaction)."""
        ...

    async def delete_submission(self, video_id: uuid.UUID) -> None:
        """Delete a video and (by ON DELETE CASCADE) its runs, in one transaction."""
        ...

    async def get_video(self, video_id: uuid.UUID) -> Video | None: ...

    async def get_latest_run(self, video_id: uuid.UUID) -> VerificationRun | None: ...

    async def list_videos(self, limit: int, offset: int) -> tuple[Sequence[Video], int]:
        """Newest first. Returns (page, total number of videos)."""
        ...


class SqlVideoRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add_submission(self, video: Video, run: VerificationRun) -> None:
        self.session.add_all([video, run])
        try:
            await self.session.commit()
        except BaseException:
            await self.session.rollback()
            raise

    async def delete_submission(self, video_id: uuid.UUID) -> None:
        try:
            await self.session.execute(delete(Video).where(Video.id == video_id))
            await self.session.commit()
        except BaseException:
            await self.session.rollback()
            raise

    async def get_video(self, video_id: uuid.UUID) -> Video | None:
        return await self.session.get(Video, video_id)

    async def get_latest_run(self, video_id: uuid.UUID) -> VerificationRun | None:
        result = await self.session.scalars(
            select(VerificationRun)
            .where(VerificationRun.video_id == video_id)
            .order_by(VerificationRun.created_at.desc(), VerificationRun.id.desc())
            .limit(1)
        )
        return result.first()

    async def list_videos(self, limit: int, offset: int) -> tuple[Sequence[Video], int]:
        total = await self.session.scalar(select(func.count()).select_from(Video))
        result = await self.session.scalars(
            select(Video)
            # id breaks ties between videos created in the same transaction/instant,
            # so pages never overlap or skip rows.
            .order_by(Video.created_at.desc(), Video.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return result.all(), int(total or 0)
