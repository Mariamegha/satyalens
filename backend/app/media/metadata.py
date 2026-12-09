"""Turn ffprobe's JSON output into validated, typed video metadata.

Only the fields below are requested from ffprobe (see FFPROBE_SHOW_ENTRIES). In
particular no `tags` are read: container tags can hold titles, device names or
GPS locations, which this system has no reason to store or log.

Rules for untrusted or incomplete output:
- No decodable video stream: rejected. Cover art (`attached_pic`, e.g. an album
  image in an audio file) does not count as video.
- Missing or non-positive width/height: rejected; a video must have a picture.
- Duration: the container's value, else the video stream's; unknown is allowed
  (None), but it is never negative, infinite or NaN.
- Frame rate: average rate, else the nominal rate, kept only within 0-1000 fps
  (containers report placeholders such as `0/0` or `90000/1`).
- No audio stream is normal: has_audio=False and audio_codec=None.
"""

import json
import math
import re
from dataclasses import asdict, dataclass
from fractions import Fraction
from typing import Any

from app.core.exceptions import InvalidVideoError

FFPROBE_SHOW_ENTRIES = (
    "format=format_name,duration"
    ":stream=index,codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,duration"
    ":stream_disposition=attached_pic"
)
MAX_DIMENSION = 16384  # larger than any real video; guards against garbage values
MAX_FRAME_RATE = 1000.0
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.,-]")

UNREADABLE = "The file could not be read as a video."


@dataclass(frozen=True)
class MediaMetadata:
    container_format: str | None  # ffprobe format_name, e.g. "mov,mp4,m4a,3gp,3g2,mj2"
    duration_seconds: float | None
    width: int
    height: int
    video_codec: str | None
    frame_rate: float | None
    has_audio: bool
    audio_codec: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_ffprobe_output(raw: bytes) -> MediaMetadata:
    try:
        data = json.loads(raw or b"{}")
    except ValueError as exc:
        raise InvalidVideoError(UNREADABLE) from exc
    if not isinstance(data, dict):
        raise InvalidVideoError(UNREADABLE)

    streams = [s for s in data.get("streams") or [] if isinstance(s, dict)]
    raw_format = data.get("format")
    fmt: dict[str, Any] = raw_format if isinstance(raw_format, dict) else {}

    video = next((s for s in streams if _is_video(s)), None)
    if video is None:
        raise InvalidVideoError("The file contains no video stream.")

    width, height = _dimension(video.get("width")), _dimension(video.get("height"))
    if width is None or height is None:
        raise InvalidVideoError("The video has missing or invalid dimensions.")

    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = _positive_float(fmt.get("duration"))
    if duration is None:
        duration = _positive_float(video.get("duration"))

    return MediaMetadata(
        container_format=_name(fmt.get("format_name"), 64),
        duration_seconds=duration,
        width=width,
        height=height,
        video_codec=_name(video.get("codec_name"), 32),
        frame_rate=_frame_rate(video.get("avg_frame_rate"))
        or _frame_rate(video.get("r_frame_rate")),
        has_audio=audio is not None,
        audio_codec=_name(audio.get("codec_name"), 32) if audio else None,
    )


def _is_video(stream: dict[str, Any]) -> bool:
    disposition = stream.get("disposition")
    attached_pic = isinstance(disposition, dict) and disposition.get("attached_pic") == 1
    return stream.get("codec_type") == "video" and not attached_pic


def _dimension(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 < value <= MAX_DIMENSION else None


def _positive_float(value: Any) -> float | None:
    try:
        number = float(str(value))
    except ValueError:
        return None  # e.g. "N/A" for some live-recorded WebM files
    return number if math.isfinite(number) and number > 0 else None


def _frame_rate(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        rate = Fraction(value)
    except (ValueError, ZeroDivisionError):
        return None  # "0/0" and other placeholders
    fps = float(rate)
    return round(fps, 3) if 0 < fps <= MAX_FRAME_RATE else None


def _name(value: Any, max_length: int) -> str | None:
    """Codec/format identifiers only: keep a short, plain-ASCII token."""
    if not isinstance(value, str):
        return None
    cleaned = _SAFE_NAME.sub("", value)[:max_length]
    return cleaned or None
