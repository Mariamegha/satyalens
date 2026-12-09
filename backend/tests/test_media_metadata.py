"""ffprobe output parsing: complete, partial, malformed and hostile outputs."""

import json
from typing import Any

import pytest

from app.core.exceptions import InvalidVideoError
from app.media.metadata import FFPROBE_SHOW_ENTRIES, MediaMetadata, parse_ffprobe_output

VIDEO = {
    "index": 0,
    "codec_type": "video",
    "codec_name": "h264",
    "width": 1280,
    "height": 720,
    "avg_frame_rate": "30000/1001",
    "r_frame_rate": "30000/1001",
    "duration": "9.5",
    "disposition": {"attached_pic": 0},
}
AUDIO = {"index": 1, "codec_type": "audio", "codec_name": "aac", "avg_frame_rate": "0/0"}
FORMAT = {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "10.0"}


def probe(streams: list[dict[str, Any]], fmt: dict[str, Any] | None = None) -> MediaMetadata:
    return parse_ffprobe_output(
        json.dumps({"streams": streams, "format": FORMAT if fmt is None else fmt}).encode()
    )


def with_video(**changes: Any) -> dict[str, Any]:
    stream = {**VIDEO, **changes}
    return {k: v for k, v in stream.items() if v is not ...}


def test_full_metadata() -> None:
    assert probe([VIDEO, AUDIO]) == MediaMetadata(
        container_format="mov,mp4,m4a,3gp,3g2,mj2",
        duration_seconds=10.0,
        width=1280,
        height=720,
        video_codec="h264",
        frame_rate=29.97,
        has_audio=True,
        audio_codec="aac",
    )


def test_video_without_audio() -> None:
    meta = probe([VIDEO])
    assert meta.has_audio is False and meta.audio_codec is None


def test_audio_codec_may_be_unknown() -> None:
    meta = probe([VIDEO, {"codec_type": "audio"}])
    assert meta.has_audio is True and meta.audio_codec is None


def test_first_real_video_stream_is_used_and_cover_art_ignored() -> None:
    cover = with_video(codec_name="mjpeg", width=64, height=64, disposition={"attached_pic": 1})
    meta = probe([cover, VIDEO])
    assert (meta.video_codec, meta.width) == ("h264", 1280)


@pytest.mark.parametrize(
    "streams",
    [
        [],
        [AUDIO],
        [with_video(disposition={"attached_pic": 1}), AUDIO],  # audio file with cover art
        [{"codec_type": "subtitle"}],
    ],
)
def test_no_video_stream_is_rejected(streams: list[dict[str, Any]]) -> None:
    with pytest.raises(InvalidVideoError, match="no video stream"):
        probe(streams)


@pytest.mark.parametrize(
    "changes",
    [
        {"width": ...},
        {"height": 0},
        {"width": -1},
        {"width": "1280"},
        {"height": True},
        {"width": 100_000},
    ],
)
def test_invalid_dimensions_are_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(InvalidVideoError, match="dimensions"):
        probe([with_video(**changes)])


@pytest.mark.parametrize(
    ("format_duration", "stream_duration", "expected"),
    [
        ("10.0", "9.5", 10.0),
        ("N/A", "9.5", 9.5),  # container lacks it: fall back to the stream
        (None, None, None),  # unknown is allowed
        ("nan", "inf", None),
        ("-3", "0", None),
        ("0", ..., None),
    ],
)
def test_duration(format_duration: Any, stream_duration: Any, expected: float | None) -> None:
    fmt = {"format_name": "x", "duration": format_duration}
    assert probe([with_video(duration=stream_duration)], fmt).duration_seconds == expected


@pytest.mark.parametrize(
    ("avg", "nominal", "expected"),
    [
        ("25/1", "25/1", 25.0),
        ("0/0", "24000/1001", 23.976),  # average unknown: nominal rate
        ("0/0", "90000/1", None),  # placeholder timebase, not a frame rate
        ("garbage", ..., None),
        (..., ..., None),
        ("30", "30", 30.0),
    ],
)
def test_frame_rate(avg: Any, nominal: Any, expected: float | None) -> None:
    meta = probe([with_video(avg_frame_rate=avg, r_frame_rate=nominal)])
    assert meta.frame_rate == expected


@pytest.mark.parametrize(
    "raw",
    [b"", b"not json", b"[]", b'"text"', b'{"streams": "x"}', b"null"],
)
def test_malformed_output_is_rejected(raw: bytes) -> None:
    with pytest.raises(InvalidVideoError):
        parse_ffprobe_output(raw)


def test_missing_format_section_is_tolerated() -> None:
    meta = probe([VIDEO], fmt={})
    assert meta.container_format is None and meta.duration_seconds == 9.5


def test_codec_and_format_names_are_sanitised_and_capped() -> None:
    meta = probe(
        [with_video(codec_name="h264<script>\n" + "x" * 100), {**AUDIO, "codec_name": 5}],
        {"format_name": "mp4 ; rm -rf /" + "y" * 100},
    )
    assert meta.video_codec is not None and len(meta.video_codec) <= 32
    assert "<" not in meta.video_codec and "\n" not in meta.video_codec
    assert meta.container_format is not None and len(meta.container_format) <= 64
    assert " " not in meta.container_format and ";" not in meta.container_format
    assert meta.audio_codec is None


def test_no_tags_are_requested_from_ffprobe() -> None:
    # Container tags can hold titles, devices or GPS locations: never read them.
    assert "tags" not in FFPROBE_SHOW_ENTRIES


def test_as_dict_is_json_serialisable() -> None:
    assert json.loads(json.dumps(probe([VIDEO, AUDIO]).as_dict()))["width"] == 1280
