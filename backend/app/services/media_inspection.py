"""Media inspection: is the STORED video a readable video within the limits?

Given an object key, this service downloads the object into a private temporary
directory, checks it against the configured limits, runs ffprobe on it and
returns validated metadata. The temporary directory is removed in every case,
including failures and cancellation.

It touches no database and knows nothing about Celery, so it is easy to test and
to reuse in later pipeline steps (audio and frame extraction will need the same
local copy).

Errors (all safe to log and store; none contain file contents or paths):
- permanent, the video is rejected: InvalidVideoError, FileTooLargeError,
  VideoTooLongError, StoredVideoMissingError, StoredVideoMismatchError
- transient, worth retrying: StorageError, MediaInspectionUnavailableError
"""

import logging
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath

from app.core.config import Settings
from app.core.exceptions import (
    MediaInspectionUnavailableError,
    StoredVideoMismatchError,
    StoredVideoMissingError,
)
from app.media.limits import ensure_duration_within_limit, ensure_size_within_limit
from app.media.metadata import MediaMetadata
from app.media.probe import MediaProber
from app.media.validation import SUPPORTED_FORMATS
from app.storage.object_storage import ObjectNotFoundError, ObjectStorage

logger = logging.getLogger("app.media")

TEMP_PREFIX = "satyalens-media-"


@asynccontextmanager
async def local_copy(storage: ObjectStorage, storage_key: str) -> AsyncIterator[Path]:
    """Download `storage_key` into a fresh private temp dir; always remove it after."""
    # The key is server-generated (videos/YYYY/MM/DD/<uuid>.<ext>); only its known
    # extension is reused, so ffprobe sees a sensible name and no path is derived
    # from user input.
    suffix = PurePosixPath(storage_key).suffix.lower()
    name = "video" + (suffix if suffix in SUPPORTED_FORMATS else "")
    tmp_dir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))  # mode 0700 on POSIX
    try:
        path = tmp_dir / name
        try:
            await storage.download_file(storage_key, path)
        except ObjectNotFoundError as exc:
            raise StoredVideoMissingError() from exc
        yield path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if tmp_dir.exists():  # e.g. a file still open on Windows
            logger.warning("temporary media directory could not be removed")


class MediaInspectionService:
    def __init__(
        self, settings: Settings, storage: ObjectStorage, prober: MediaProber | None
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.prober = prober

    async def inspect_stored_video(self, storage_key: str, expected_size: int) -> MediaMetadata:
        if self.prober is None:
            # Configuration problem on this worker (ffprobe missing): not the
            # video's fault, so this is retried rather than rejected.
            raise MediaInspectionUnavailableError()

        async with local_copy(self.storage, storage_key) as path:
            actual_size = path.stat().st_size
            ensure_size_within_limit(actual_size, self.settings)
            if actual_size != expected_size:
                raise StoredVideoMismatchError()
            metadata = await self.prober.probe(path)

        ensure_duration_within_limit(metadata.duration_seconds, self.settings)
        return metadata
