"""Size and duration limits, shared by the upload API and the worker.

Both enforce the same settings (`VIDEO_MAX_BYTES`, `VIDEO_MAX_DURATION_SECONDS`)
with the same messages, so a limit cannot drift between the two checks.
"""

from app.core.config import Settings
from app.core.exceptions import FileTooLargeError, VideoTooLongError


def ensure_size_within_limit(size_bytes: int, settings: Settings) -> None:
    if size_bytes > settings.video_max_bytes:
        limit_mib = settings.video_max_bytes / (1024 * 1024)
        raise FileTooLargeError(f"The video exceeds the {limit_mib:g} MiB size limit.")


def ensure_duration_within_limit(duration_seconds: float | None, settings: Settings) -> None:
    """Unknown duration (None) passes: some valid containers do not report one."""
    limit = settings.video_max_duration_seconds
    if duration_seconds is not None and duration_seconds > limit:
        raise VideoTooLongError(
            f"The video is {duration_seconds:.0f} s long; the limit is {limit:g} s."
        )
