"""ffprobe wrapper: confirms a file decodes as video and reads its metadata.

Used twice with the same parsing and validation (app/media/metadata.py): by the
API on upload, and by the worker on the stored object (the authoritative check).

ffprobe runs in a worker thread via `subprocess.run`, not an asyncio subprocess:
asyncio subprocesses are unavailable on Windows' selector event loop (used by
`uvicorn --reload`), and a thread works on every platform. It is given a fixed
argument list (no shell) and only a local file path.
"""

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Protocol

import anyio

from app.core.config import Settings
from app.core.exceptions import InvalidVideoError, MediaInspectionUnavailableError
from app.media.metadata import (
    FFPROBE_SHOW_ENTRIES,
    UNREADABLE,
    MediaMetadata,
    parse_ffprobe_output,
)

logger = logging.getLogger("app.media")

__all__ = ["FfprobeProber", "MediaProber", "build_prober", "parse_ffprobe_output"]


class MediaProber(Protocol):
    async def probe(self, path: Path) -> MediaMetadata: ...


class FfprobeProber:
    def __init__(self, executable: str, timeout: float) -> None:
        self.executable = executable
        self.timeout = timeout

    async def probe(self, path: Path) -> MediaMetadata:
        return await anyio.to_thread.run_sync(self._probe_sync, path)

    def _probe_sync(self, path: Path) -> MediaMetadata:
        command = [
            self.executable,
            "-v",
            "error",
            "-show_entries",
            FFPROBE_SHOW_ENTRIES,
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
            raise InvalidVideoError(UNREADABLE)  # stderr may echo file contents: not kept
        return parse_ffprobe_output(completed.stdout)


def build_prober(settings: Settings) -> MediaProber | None:
    """The configured ffprobe, or None when it is not installed."""
    executable = settings.ffprobe_path or shutil.which("ffprobe")
    if not executable:
        return None
    return FfprobeProber(executable, settings.ffprobe_timeout)
