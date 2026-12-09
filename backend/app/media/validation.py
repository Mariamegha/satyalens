"""Upload validation that needs no external tools.

Three independent signals must agree before a file is accepted:
1. the file extension is on the allow-list,
2. the client-declared Content-Type matches it (or is a generic type), and
3. the first bytes match the container family (ISO-BMFF for MP4/MOV/3GP,
   Matroska/EBML for WebM/MKV).

Clients control (1) and (2), so (3) is the real check; ffprobe (see probe.py)
then confirms the file actually decodes as video.
"""

import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from app.core.exceptions import InvalidVideoError, UnsupportedMediaTypeError

ISO_BMFF = "iso_bmff"
MATROSKA = "matroska"


@dataclass(frozen=True)
class VideoFormat:
    extension: str
    mime_type: str  # canonical type stored in the database
    container: str
    accepted_content_types: frozenset[str]


SUPPORTED_FORMATS: dict[str, VideoFormat] = {
    fmt.extension: fmt
    for fmt in (
        VideoFormat(".mp4", "video/mp4", ISO_BMFF, frozenset({"video/mp4"})),
        VideoFormat(".mov", "video/quicktime", ISO_BMFF, frozenset({"video/quicktime"})),
        VideoFormat(".3gp", "video/3gpp", ISO_BMFF, frozenset({"video/3gpp"})),
        VideoFormat(".webm", "video/webm", MATROSKA, frozenset({"video/webm"})),
        VideoFormat(".mkv", "video/x-matroska", MATROSKA, frozenset({"video/x-matroska"})),
    )
}
# What generic clients (curl, some browsers) send when they do not know the type.
GENERIC_CONTENT_TYPES = frozenset({"", "application/octet-stream"})

# Bytes needed by sniff_container().
SNIFF_BYTES = 16
_ISO_BMFF_BOXES = {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"}
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
MAX_FILENAME_LENGTH = 255


@dataclass(frozen=True)
class ValidatedUpload:
    display_filename: str  # sanitised, for display only; never used as a storage path
    format: VideoFormat


def supported_extensions() -> list[str]:
    return sorted(SUPPORTED_FORMATS)


def sanitize_filename(raw: str | None) -> str:
    """Keep only the final path component, without control characters, length-capped."""
    name = unicodedata.normalize("NFC", raw or "")
    # Strip directories from both POSIX and Windows style paths ("../../x", "C:\\x").
    name = PureWindowsPath(PurePosixPath(name).name).name
    name = _CONTROL_CHARS.sub("", name).strip().strip(".")
    if len(name) > MAX_FILENAME_LENGTH:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 10:
            name = stem[: MAX_FILENAME_LENGTH - len(ext) - 1] + "." + ext
        else:
            name = name[:MAX_FILENAME_LENGTH]
    return name or "upload"


def sniff_container(header: bytes) -> str | None:
    if len(header) >= 8 and header[4:8] in _ISO_BMFF_BOXES:
        return ISO_BMFF
    if header.startswith(_EBML_MAGIC):
        return MATROSKA
    return None


def validate_upload(
    filename: str | None, content_type: str | None, header: bytes
) -> ValidatedUpload:
    display = sanitize_filename(filename)
    extension = PurePosixPath(display.lower()).suffix
    fmt = SUPPORTED_FORMATS.get(extension)
    if fmt is None:
        raise UnsupportedMediaTypeError(
            f"Unsupported file type. Supported extensions: {', '.join(supported_extensions())}."
        )

    declared = (content_type or "").split(";")[0].strip().lower()
    if declared not in fmt.accepted_content_types | GENERIC_CONTENT_TYPES:
        raise UnsupportedMediaTypeError(
            f"Content-Type does not match a {extension} video (expected {fmt.mime_type})."
        )

    if sniff_container(header) != fmt.container:
        raise InvalidVideoError(f"The file content is not a valid {extension} video.")

    return ValidatedUpload(display_filename=display, format=fmt)
