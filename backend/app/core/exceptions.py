"""Application errors that map cleanly onto the standard error envelope.

Raise `AppError` (or a subclass) from services; `app.core.errors` turns it into

    {"error": {"code": ..., "message": ..., "request_id": ...}}

`message` is shown to API clients, so it must never contain internal details,
object keys, file contents or credentials.
"""


class AppError(Exception):
    status_code: int = 500
    code: str = "internal_error"
    message: str = "An unexpected error occurred."

    def __init__(self, message: str | None = None) -> None:
        if message is not None:
            self.message = message
        super().__init__(self.message)


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"


class EmptyFileError(AppError):
    status_code = 400
    code = "empty_file"
    message = "The uploaded file is empty."


class FileTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"


class InvalidVideoError(AppError):
    status_code = 422
    code = "invalid_video"


class VideoTooLongError(AppError):
    status_code = 422
    code = "video_too_long"


class MediaInspectionUnavailableError(AppError):
    status_code = 503
    code = "media_inspection_unavailable"
    message = "Video inspection is temporarily unavailable. Please try again later."


class StorageUnavailableError(AppError):
    status_code = 503
    code = "storage_unavailable"
    message = "The video could not be stored right now. Please try again later."


class QueueUnavailableError(AppError):
    status_code = 503
    code = "queue_unavailable"
    message = "The video could not be queued for processing. Please try again later."


class SubmissionPersistenceError(AppError):
    status_code = 500
    code = "submission_failed"
    message = "The video could not be saved. Please try again."


class StoredVideoMissingError(AppError):
    """Worker: the video's object is not in storage (deleted or never written)."""

    status_code = 422
    code = "stored_video_missing"
    message = "The stored video could not be found."


class StoredVideoMismatchError(AppError):
    """Worker: the stored object's size differs from what was recorded at upload."""

    status_code = 422
    code = "stored_video_mismatch"
    message = "The stored video does not match the uploaded file."


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
