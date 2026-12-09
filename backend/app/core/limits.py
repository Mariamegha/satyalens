"""Request body size limit, enforced while the body streams in.

FastAPI/Starlette parse a multipart upload completely (spooling it to disk)
before the route runs, so a size check inside the route would come too late to
protect the server. This pure ASGI middleware rejects oversized requests early:

- a declared `Content-Length` above the limit is refused before any body is read;
- otherwise (e.g. chunked uploads) the bytes are counted as they arrive and the
  request is cut off with 413 as soon as the limit is passed.

The limit is the per-file video limit plus a small allowance for multipart
headers; the exact per-file limit is checked again by the submission service.
"""

import contextlib
import json
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import REQUEST_ID_HEADER

MULTIPART_OVERHEAD_BYTES = 1024 * 1024  # boundaries, part headers, small form fields


class _BodyTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = _content_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            await self._reject(scope, send)
            return

        received = 0
        exceeded = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    exceeded = True
                    raise _BodyTooLargeError()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if exceeded:
                # The app turned the aborted read into its own error response
                # (e.g. FastAPI's 400 "error parsing the body"): replace it.
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        with contextlib.suppress(_BodyTooLargeError):
            await self.app(scope, limited_receive, guarded_send)
        if exceeded and not response_started:
            await self._reject(scope, send)

    async def _reject(self, scope: Scope, send: Send) -> None:
        request_id = str(scope.get("state", {}).get("request_id", "unknown"))
        limit_mib = self.max_body_bytes / (1024 * 1024)
        body: dict[str, Any] = {
            "error": {
                "code": "payload_too_large",
                "message": f"Request body exceeds the {limit_mib:.0f} MiB limit.",
                "request_id": request_id,
            }
        }
        payload = json.dumps(body).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                    (REQUEST_ID_HEADER.lower().encode(), request_id.encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None
