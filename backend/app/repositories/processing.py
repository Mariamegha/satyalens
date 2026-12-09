"""Database writes for pipeline steps run by the worker.

Status transitions for media inspection (no new statuses):

    run PENDING  --claim-->  run RUNNING, video PROCESSING, agent_run RUNNING (new attempt)
    success      -->  video metadata + media_inspected_at; agent_run SUCCEEDED
                      (run stays RUNNING, video PROCESSING: later steps continue)
    rejection    -->  agent_run FAILED; run FAILED (+ summary); video FAILED
    transient    -->  agent_run FAILED for this attempt; run stays RUNNING (retried)
    gave up      -->  any RUNNING agent_run FAILED; run FAILED; video FAILED

Every method is one short transaction. `claim` locks the run and video rows
(`SELECT ... FOR UPDATE`), so concurrent deliveries of the same task are
serialised: the second sees the first's outcome instead of racing it.
Metadata lives only in `videos` (written with UPDATE), so repeating a step never
duplicates results; `agent_runs` keeps one row per attempt as an execution log
(ADR 0002).
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AgentRun,
    AgentRunStatus,
    RunStatus,
    VerificationRun,
    Video,
    VideoStatus,
)
from app.media.metadata import MediaMetadata

MEDIA_INSPECTION = "media_inspection"
TERMINAL_RUN_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})

ClaimOutcome = Literal["claimed", "not_found", "already_finished", "already_inspected"]


@dataclass(frozen=True)
class Claim:
    outcome: ClaimOutcome
    video_id: uuid.UUID
    run_id: uuid.UUID
    storage_key: str = ""
    size_bytes: int = 0
    agent_run_id: uuid.UUID | None = None
    attempt: int = 0


def _now() -> datetime:
    return datetime.now(UTC)


class SqlProcessingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def claim_media_inspection(self, video_id: uuid.UUID, run_id: uuid.UUID) -> Claim:
        async with self.session.begin():
            row = (
                await self.session.execute(
                    select(VerificationRun, Video)
                    .join(Video, Video.id == VerificationRun.video_id)
                    .where(VerificationRun.id == run_id, VerificationRun.video_id == video_id)
                    .with_for_update()
                )
            ).first()
            if row is None:
                return Claim("not_found", video_id, run_id)
            run, video = row
            if run.status in TERMINAL_RUN_STATUSES:
                return Claim("already_finished", video_id, run_id)
            if video.media_inspected_at is not None:
                return Claim("already_inspected", video_id, run_id)

            previous = await self.session.scalar(
                select(func.max(AgentRun.attempt)).where(
                    AgentRun.verification_run_id == run_id,
                    AgentRun.agent_name == MEDIA_INSPECTION,
                )
            )
            now = _now()
            run.status = RunStatus.RUNNING
            run.started_at = run.started_at or now
            video.status = VideoStatus.PROCESSING
            agent_run = AgentRun(
                id=uuid.uuid4(),
                verification_run_id=run_id,
                agent_name=MEDIA_INSPECTION,
                attempt=(previous or 0) + 1,
                status=AgentRunStatus.RUNNING,
                started_at=now,
            )
            self.session.add(agent_run)
            return Claim(
                "claimed",
                video_id,
                run_id,
                storage_key=video.storage_key,
                size_bytes=video.size_bytes,
                agent_run_id=agent_run.id,
                attempt=agent_run.attempt,
            )

    async def record_media_inspected(self, claim: Claim, metadata: MediaMetadata) -> None:
        now = _now()
        values = {
            "container_format": metadata.container_format,
            "width": metadata.width,
            "height": metadata.height,
            "video_codec": metadata.video_codec,
            "frame_rate": metadata.frame_rate,
            "has_audio": metadata.has_audio,
            "audio_codec": metadata.audio_codec,
            "media_inspected_at": now,
        }
        if metadata.duration_seconds is not None:  # keep the upload-time value otherwise
            values["duration_seconds"] = metadata.duration_seconds
        async with self.session.begin():
            await self.session.execute(
                update(Video).where(Video.id == claim.video_id).values(**values)
            )
            await self._finish_agent_run(
                claim, AgentRunStatus.SUCCEEDED, now, output=metadata.as_dict()
            )

    async def record_media_rejected(self, claim: Claim, error_code: str, message: str) -> None:
        """The video itself is unusable: the step, the run and the video fail."""
        now = _now()
        async with self.session.begin():
            await self._finish_agent_run(
                claim, AgentRunStatus.FAILED, now, error_type=error_code, error_message=message
            )
            await self._fail_run_and_video(claim.run_id, claim.video_id, now, message)

    async def record_attempt_failed(self, claim: Claim, error_type: str) -> None:
        """A transient failure: this attempt failed, the run stays RUNNING for a retry."""
        async with self.session.begin():
            await self._finish_agent_run(
                claim,
                AgentRunStatus.FAILED,
                _now(),
                error_type=error_type,
                error_message="Temporary failure; the step will be retried.",
            )

    async def record_processing_abandoned(
        self, video_id: uuid.UUID, run_id: uuid.UUID, error_type: str, message: str
    ) -> None:
        """Retries exhausted or an unexpected error: fail whatever is still open."""
        now = _now()
        async with self.session.begin():
            run = await self.session.scalar(
                select(VerificationRun)
                .where(VerificationRun.id == run_id, VerificationRun.video_id == video_id)
                .with_for_update()
            )
            if run is None or run.status in TERMINAL_RUN_STATUSES:
                return
            await self.session.execute(
                update(AgentRun)
                .where(
                    AgentRun.verification_run_id == run_id,
                    AgentRun.status == AgentRunStatus.RUNNING,
                )
                .values(
                    status=AgentRunStatus.FAILED,
                    completed_at=now,
                    error_type=error_type,
                    error_message=message,
                )
            )
            await self._fail_run_and_video(run_id, video_id, now, message)

    async def _finish_agent_run(
        self,
        claim: Claim,
        status: AgentRunStatus,
        now: datetime,
        *,
        output: dict[str, object] | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> None:
        values: dict[str, object] = {
            "status": status,
            "completed_at": now,
            "error_type": error_type,
            "error_message": error_message,
        }
        if output is not None:
            values["output_metadata"] = output
        await self.session.execute(
            update(AgentRun).where(AgentRun.id == claim.agent_run_id).values(**values)
        )

    async def _fail_run_and_video(
        self, run_id: uuid.UUID, video_id: uuid.UUID, now: datetime, message: str
    ) -> None:
        await self.session.execute(
            update(VerificationRun)
            .where(VerificationRun.id == run_id)
            .values(
                status=RunStatus.FAILED,
                started_at=func.coalesce(VerificationRun.started_at, now),
                completed_at=now,
                summary=message,
            )
        )
        await self.session.execute(
            update(Video).where(Video.id == video_id).values(status=VideoStatus.FAILED)
        )
