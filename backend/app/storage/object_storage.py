"""Small object-storage abstraction over the S3 API.

The app talks to storage only through `ObjectStorage`, so tests use an in-memory
fake and production can point at any S3-compatible service. Locally that is the
docker-compose SILO service and its existing `satyalens-media` bucket.

boto3 is synchronous, so every call runs in a worker thread to keep the event
loop free. Creating the client does not open a connection.
"""

import logging
from pathlib import Path
from typing import Any, BinaryIO, Protocol

import anyio
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings

logger = logging.getLogger("app.storage")


class StorageError(Exception):
    """Storage operation failed. The message never includes credentials."""


class ObjectNotFoundError(StorageError):
    """The requested key does not exist (permanent: retrying will not help)."""


class ObjectStorage(Protocol):
    async def upload_file(self, key: str, fileobj: BinaryIO, content_type: str) -> None:
        """Upload `fileobj` (read from its current position) to `key`."""
        ...

    async def download_file(self, key: str, path: Path) -> None:
        """Write the object at `key` to the local file `path`.

        Raises ObjectNotFoundError if the key does not exist, StorageError otherwise.
        """
        ...

    async def delete_object(self, key: str) -> None:
        """Delete `key`. Deleting a missing key is not an error."""
        ...

    async def check(self) -> None:
        """Raise StorageError unless the bucket is reachable."""
        ...


class S3ObjectStorage:
    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls, settings: Settings) -> "S3ObjectStorage":
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
            region_name=settings.s3_region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},  # bucket in the path: works with SILO/MinIO
                connect_timeout=settings.s3_connect_timeout,
                read_timeout=settings.s3_read_timeout,
                retries={"max_attempts": 3, "mode": "standard"},
                # Only send/verify checksums when the API requires them: the most
                # compatible choice for S3-compatible (non-AWS) servers.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )
        return cls(client, settings.s3_bucket)

    async def upload_file(self, key: str, fileobj: BinaryIO, content_type: str) -> None:
        def _upload() -> None:
            self._client.upload_fileobj(
                fileobj, self.bucket, key, ExtraArgs={"ContentType": content_type}
            )

        await self._run("upload", _upload)

    async def download_file(self, key: str, path: Path) -> None:
        def _download() -> None:
            self._client.download_file(self.bucket, key, str(path))

        await self._run("download", _download)

    async def delete_object(self, key: str) -> None:
        await self._run("delete", lambda: self._client.delete_object(Bucket=self.bucket, Key=key))

    async def check(self) -> None:
        # A health check may be abandoned on timeout; uploads and deletes never are,
        # so their outcome is always known.
        await self._run(
            "check",
            lambda: self._client.head_bucket(Bucket=self.bucket),
            abandon_on_cancel=True,
        )

    async def _run(self, operation: str, func: Any, abandon_on_cancel: bool = False) -> None:
        try:
            await anyio.to_thread.run_sync(func, abandon_on_cancel=abandon_on_cancel)
        except ClientError as exc:
            if _is_not_found(exc):
                raise ObjectNotFoundError(f"object storage {operation}: object not found") from exc
            raise StorageError(f"object storage {operation} failed ({type(exc).__name__})") from exc
        except (BotoCoreError, OSError) as exc:
            # Error type only: botocore messages can include endpoints and bucket names.
            raise StorageError(f"object storage {operation} failed ({type(exc).__name__})") from exc


def _is_not_found(exc: ClientError) -> bool:
    error = exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return error.get("Code") in {"404", "NoSuchKey", "NotFound"} or status == 404
