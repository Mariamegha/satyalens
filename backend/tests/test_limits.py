"""BodySizeLimitMiddleware, driven at the ASGI level (covers bodies without Content-Length)."""

import json
from typing import Any

import pytest
from starlette.types import Message, Receive, Scope, Send

from app.core.limits import BodySizeLimitMiddleware


async def _reading_app(scope: Scope, receive: Receive, send: Send) -> None:
    """Reads the whole body, then answers 200 (or 400 if the read is aborted)."""
    try:
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
    except Exception:
        await send({"type": "http.response.start", "status": 400, "headers": []})
        await send({"type": "http.response.body", "body": b"parse error"})
        raise
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _call(chunks: list[bytes], headers: list[tuple[bytes, bytes]]) -> list[Message]:
    middleware = BodySizeLimitMiddleware(_reading_app, max_body_bytes=10)
    pending = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        return pending.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "headers": headers,
        "state": {"request_id": "req-1"},
    }
    await middleware(scope, receive, send)
    return sent


@pytest.mark.anyio
async def test_declared_content_length_over_limit_rejected_without_reading() -> None:
    sent = await _call([b"x" * 50], [(b"content-length", b"50")])
    assert sent[0]["status"] == 413
    body = json.loads(sent[1]["body"])
    assert body["error"]["code"] == "payload_too_large"
    assert body["error"]["request_id"] == "req-1"


@pytest.mark.anyio
async def test_streamed_body_over_limit_cut_off() -> None:
    sent = await _call([b"x" * 6, b"x" * 6, b"x" * 6], [])
    statuses = [m["status"] for m in sent if m["type"] == "http.response.start"]
    assert statuses == [413]  # the app's own 400 was replaced


@pytest.mark.anyio
async def test_body_within_limit_passes() -> None:
    sent = await _call([b"x" * 5, b"x" * 5], [(b"content-length", b"10")])
    assert sent[0]["status"] == 200


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
