"""Video API schemas. The internal storage key is deliberately never exposed."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.db.models import RunStatus, Verdict, VideoStatus


class _FromORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class VerificationRunSummary(_FromORM):
    id: uuid.UUID
    status: RunStatus
    verdict: Verdict | None
    confidence: float | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    summary: str | None = Field(
        description="Outcome in plain words, e.g. why processing failed. Never internal details."
    )


class VideoSubmissionResponse(BaseModel):
    video_id: uuid.UUID
    verification_run_id: uuid.UUID
    status: VideoStatus = Field(description="Video processing status (initially 'uploaded').")
    verification_status: RunStatus = Field(
        description="Status of the first verification run (initially 'pending')."
    )
    created_at: datetime


class VideoSummary(_FromORM):
    id: uuid.UUID
    original_filename: str
    mime_type: str
    size_bytes: int
    duration_seconds: float | None
    status: VideoStatus
    created_at: datetime


class VideoMedia(BaseModel):
    """Technical metadata from inspecting the stored video (no container tags)."""

    container_format: str | None
    width: int
    height: int
    video_codec: str | None
    frame_rate: float | None
    has_audio: bool
    audio_codec: str | None
    inspected_at: datetime


class VideoDetail(VideoSummary):
    updated_at: datetime
    media: VideoMedia | None = Field(
        description="Null until the worker has inspected the stored video."
    )
    latest_verification_run: VerificationRunSummary | None


class VideoPage(BaseModel):
    items: list[VideoSummary]
    total: int
    limit: int
    offset: int
