"""ffprobe wrapper: confirms a file decodes as video and measures its duration.

ffprobe runs in a worker thread via `subprocess.run`, not an asyncio subprocess:
asyncio subprocesses are unavailable on Windows' selector event loop (used by
`uvicorn --reload`), and a thread works on every platform.
"""

import json
import logging
import math
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import anyio

from app.core.config import Settings
from app.core.exceptions import InvalidVideoError, MediaInspectionUnavailableError

logger = logging.getLogger("app.media")


@dataclass(frozen=True)
class ProbeResult:
    duration_seconds: float | None  # None when the container does not report one
    format_name: str


class MediaProber(Protocol):
    async def probe(self, path: Path) -> ProbeResult: ...


class FfprobeProber:
    def __init__(self, executable: str, timeout: float) -> None:
        self.executable = executable
        self.timeout = timeout

    async def probe(self, path: Path) -> ProbeResult:
        return await anyio.to_thread.run_sync(self._probe_sync, path)

    def _probe_sync(self, path: Path) -> ProbeResult:
        command = [
            self.executable,
            "-v",
            "error",
            "-show_entries",
            "format=duration,format_name:stream=codec_type",
            "-of",
            "json",
            str(path),
        ]
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                command,
                capture_output=True,
                timeout=self.timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise MediaInspectionUnavailableError() from exc
        except OSError as exc:  # executable vanished or is not runnable
            raise MediaInspectionUnavailableError() from exc

        if completed.returncode != 0:
            raise InvalidVideoError("The file could not be read as a video.")
        return parse_ffprobe_output(completed.stdout)


def parse_ffprobe_output(raw: bytes) -> ProbeResult:
    try:
        data = json.loads(raw or b"{}")
    except ValueError as exc:
        raise InvalidVideoError("The file could not be read as a video.") from exc

    streams = data.get("streams") or []
    if not any(stream.get("codec_type") == "video" for stream in streams):
        raise InvalidVideoError("The file contains no video stream.")

    fmt = data.get("format") or {}
    duration: float | None = None
    try:
        duration = float(str(fmt.get("duration")))
    except ValueError:
        duration = None  # e.g. "N/A" for some live-recorded WebM files
    if duration is not None and (not math.isfinite(duration) or duration < 0):
        duration = None
    return ProbeResult(duration_seconds=duration, format_name=str(fmt.get("format_name", "")))


def build_prober(settings: Settings) -> MediaProber | None:
    """The configured ffprobe, or None when it is not installed."""
    executable = settings.ffprobe_path or shutil.which("ffprobe")
    if not executable:
        return None
    return FfprobeProber(executable, settings.ffprobe_timeout)
