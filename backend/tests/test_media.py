"""Upload validation, ffprobe parsing/wrapper, storage keys and the S3 client wrapper."""

import io
import json
import shutil
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from app.core.config import Settings
from app.core.exceptions import (
    InvalidVideoError,
    MediaInspectionUnavailableError,
    UnsupportedMediaTypeError,
)
from app.media.probe import FfprobeProber, build_prober, parse_ffprobe_output
from app.media.validation import sanitize_filename, sniff_container, validate_upload
from app.services.video_submission import build_storage_key
from app.storage.object_storage import S3ObjectStorage, StorageError
from tests.fakes import MP4_BYTES, TEST_S3_SECRET, WEBM_BYTES

# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("clip.mp4", "clip.mp4"),
        ("../../etc/clip.mp4", "clip.mp4"),
        ("C:\\Users\\me\\clip.mp4", "clip.mp4"),
        ("bad\x00na\x1fme.mp4", "badname.mp4"),
        ("  .hidden.mp4 ", "hidden.mp4"),
        ("", "upload"),
        (None, "upload"),
        ("..", "upload"),
        ("वीडियो.mp4", "वीडियो.mp4"),  # non-Latin names are kept
    ],
)
def test_sanitize_filename(raw: str | None, expected: str) -> None:
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_caps_length_and_keeps_extension() -> None:
    name = sanitize_filename("a" * 400 + ".mp4")
    assert len(name) == 255 and name.endswith(".mp4")


def test_sniff_container() -> None:
    assert sniff_container(MP4_BYTES[:16]) == "iso_bmff"
    assert sniff_container(WEBM_BYTES[:16]) == "matroska"
    assert sniff_container(b"GIF89a.........") is None
    assert sniff_container(b"") is None


def test_validate_upload_accepts_parameters_and_case() -> None:
    result = validate_upload("CLIP.MOV", "video/quicktime; charset=binary", MP4_BYTES[:16])
    assert result.format.mime_type == "video/quicktime"
    assert result.display_filename == "CLIP.MOV"


def test_validate_upload_rejections() -> None:
    with pytest.raises(UnsupportedMediaTypeError):
        validate_upload("x.gif", "image/gif", b"GIF89a")
    with pytest.raises(UnsupportedMediaTypeError):
        validate_upload("x.mp4", "text/html", MP4_BYTES[:16])
    with pytest.raises(InvalidVideoError):
        validate_upload("x.mkv", "video/x-matroska", MP4_BYTES[:16])


# ------------------------------------------------------------------ ffprobe


def _ffprobe_json(duration: object = "12.5", codec: str = "video") -> bytes:
    return json.dumps(
        {"streams": [{"codec_type": codec}], "format": {"duration": duration, "format_name": "x"}}
    ).encode()


def test_parse_ffprobe_output() -> None:
    assert parse_ffprobe_output(_ffprobe_json()).duration_seconds == 12.5
    assert parse_ffprobe_output(_ffprobe_json("N/A")).duration_seconds is None
    assert parse_ffprobe_output(_ffprobe_json(None)).duration_seconds is None
    assert parse_ffprobe_output(_ffprobe_json("nan")).duration_seconds is None


def test_parse_ffprobe_output_requires_video_stream() -> None:
    with pytest.raises(InvalidVideoError):
        parse_ffprobe_output(_ffprobe_json(codec="audio"))
    with pytest.raises(InvalidVideoError):
        parse_ffprobe_output(b"not json")


def _fake_run(result: Any) -> Any:
    def run(*args: Any, **kwargs: Any) -> Any:
        if isinstance(result, BaseException):
            raise result
        return result

    return run


@pytest.mark.anyio
async def test_ffprobe_prober_outcomes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prober = FfprobeProber("ffprobe", timeout=1.0)
    path = tmp_path / "x.mp4"

    ok = subprocess.CompletedProcess([], 0, stdout=_ffprobe_json("3.0"), stderr=b"")
    monkeypatch.setattr(subprocess, "run", _fake_run(ok))
    assert (await prober.probe(path)).duration_seconds == 3.0

    bad = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"Invalid data")
    monkeypatch.setattr(subprocess, "run", _fake_run(bad))
    with pytest.raises(InvalidVideoError):
        await prober.probe(path)

    timeout = subprocess.TimeoutExpired("ffprobe", 1.0)
    monkeypatch.setattr(subprocess, "run", _fake_run(timeout))
    with pytest.raises(MediaInspectionUnavailableError):
        await prober.probe(path)

    monkeypatch.setattr(subprocess, "run", _fake_run(FileNotFoundError()))
    with pytest.raises(MediaInspectionUnavailableError):
        await prober.probe(path)


def test_build_prober(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert build_prober(settings) is None

    explicit = settings.model_copy(update={"ffprobe_path": "C:/tools/ffprobe.exe"})
    prober = build_prober(explicit)
    assert isinstance(prober, FfprobeProber) and prober.executable == "C:/tools/ffprobe.exe"


# ------------------------------------------------------------------ storage


def test_storage_key_format() -> None:
    video_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    key = build_storage_key(video_id, ".MP4", datetime(2026, 12, 9, tzinfo=UTC))
    assert key == "videos/2026/12/09/12345678-1234-5678-1234-567812345678.mp4"


class _FailingClient:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def upload_fileobj(self, *args: Any, **kwargs: Any) -> None:
        raise self.exc

    def delete_object(self, **kwargs: Any) -> None:
        raise self.exc

    def head_bucket(self, **kwargs: Any) -> None:
        raise self.exc


@pytest.mark.anyio
@pytest.mark.parametrize(
    "exc",
    [
        EndpointConnectionError(endpoint_url="http://secret-host:9000"),
        ClientError({"Error": {"Code": "AccessDenied", "Message": "bucket x"}}, "PutObject"),
        ConnectionResetError(),
    ],
)
async def test_s3_errors_become_storage_errors_without_details(exc: Exception) -> None:
    storage = S3ObjectStorage(_FailingClient(exc), "bucket")
    calls: list[Callable[[], Awaitable[None]]] = [
        lambda: storage.upload_file("k", io.BytesIO(b"x"), "video/mp4"),
        lambda: storage.delete_object("k"),
        storage.check,
    ]
    for call in calls:
        with pytest.raises(StorageError) as info:
            await call()
        assert "secret-host" not in str(info.value)
        assert type(exc).__name__ in str(info.value)


def test_s3_client_from_settings_makes_no_connection(settings: Settings) -> None:
    storage = S3ObjectStorage.from_settings(settings)  # 127.0.0.1:1: would fail if it connected
    assert storage.bucket == "satyalens-media"
    assert TEST_S3_SECRET not in repr(storage) and TEST_S3_SECRET not in repr(settings)


def test_storage_settings_fall_back_to_compose_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINIO_ROOT_USER", "compose-user")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "compose-pass")
    monkeypatch.setenv("MINIO_BUCKET", "compose-bucket")
    s = Settings(_env_file=None)
    assert s.s3_access_key == "compose-user"
    assert s.s3_secret_key.get_secret_value() == "compose-pass"
    assert s.s3_bucket == "compose-bucket"

    monkeypatch.setenv("S3_ACCESS_KEY", "dedicated")
    assert Settings(_env_file=None).s3_access_key == "dedicated"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
