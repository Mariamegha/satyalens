"""Video submission and metadata endpoints."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, File, Query, Request, Response, UploadFile, status

from app.api.deps import (
    MediaProberDep,
    SettingsDep,
    StorageDep,
    TaskQueueDep,
    VideoRepositoryDep,
)
from app.core.errors import get_request_id
from app.core.exceptions import NotFoundError
from app.db.models import Video
from app.media.validation import supported_extensions
from app.schemas.videos import (
    VerificationRunSummary,
    VideoDetail,
    VideoMedia,
    VideoPage,
    VideoSubmissionResponse,
    VideoSummary,
)
from app.services.video_submission import VideoSubmissionService

router = APIRouter(prefix="/videos", tags=["videos"])

_ERROR = {"description": "Error envelope: {'error': {'code', 'message', 'request_id'}}"}
SUBMIT_ERRORS: dict[int | str, dict[str, Any]] = {
    400: _ERROR,  # empty file
    413: _ERROR,  # file or request body too large
    415: _ERROR,  # unsupported extension / content type
    422: _ERROR,  # not a decodable video, too long, or missing `file` field
    500: _ERROR,  # database failure (uploaded object is cleaned up)
    503: _ERROR,  # object storage, ffprobe or task queue unavailable
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=VideoSubmissionResponse,
    summary="Submit a video for verification",
    responses=SUBMIT_ERRORS,
)
async def submit_video(
    request: Request,
    response: Response,
    file: Annotated[
        UploadFile,
        File(description=f"The video file. Supported: {', '.join(supported_extensions())}."),
    ],
    settings: SettingsDep,
    storage: StorageDep,
    repository: VideoRepositoryDep,
    prober: MediaProberDep,
    task_queue: TaskQueueDep,
) -> VideoSubmissionResponse:
    """Store the video, create its first (pending) verification run and queue it.

    Returns as soon as the background task is queued; it does not wait for it.
    The video stays `uploaded` and the run `pending`: the processing pipeline
    arrives in later phases.
    """
    service = VideoSubmissionService(settings, storage, repository, prober, task_queue)
    result = await service.submit(file, request_id=get_request_id(request))
    response.headers["Location"] = f"{request.url.path}/{result.video.id}"
    return VideoSubmissionResponse(
        video_id=result.video.id,
        verification_run_id=result.run.id,
        status=result.video.status,
        verification_status=result.run.status,
        created_at=result.video.created_at,
    )


@router.get("", response_model=VideoPage, summary="List submitted videos, newest first")
async def list_videos(
    repository: VideoRepositoryDep,
    limit: Annotated[int, Query(ge=1, le=100, description="Page size")] = 20,
    offset: Annotated[int, Query(ge=0, description="Number of videos to skip")] = 0,
) -> VideoPage:
    videos, total = await repository.list_videos(limit=limit, offset=offset)
    return VideoPage(
        items=[VideoSummary.model_validate(video) for video in videos],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{video_id}",
    response_model=VideoDetail,
    summary="Get a video's metadata and current status",
    responses={404: _ERROR, 422: _ERROR},
)
async def get_video(video_id: uuid.UUID, repository: VideoRepositoryDep) -> VideoDetail:
    video = await repository.get_video(video_id)
    if video is None:
        raise NotFoundError("Video not found.")
    latest_run = await repository.get_latest_run(video_id)
    summary = VideoSummary.model_validate(video)
    return VideoDetail(
        **summary.model_dump(),
        updated_at=video.updated_at,
        media=_media(video),
        latest_verification_run=(
            VerificationRunSummary.model_validate(latest_run) if latest_run else None
        ),
    )


def _media(video: Video) -> VideoMedia | None:
    if (
        video.media_inspected_at is None
        or video.width is None
        or video.height is None
        or video.has_audio is None
    ):
        return None
    return VideoMedia(
        container_format=video.container_format,
        width=video.width,
        height=video.height,
        video_codec=video.video_codec,
        frame_rate=video.frame_rate,
        has_audio=video.has_audio,
        audio_codec=video.audio_codec,
        inspected_at=video.media_inspected_at,
    )
