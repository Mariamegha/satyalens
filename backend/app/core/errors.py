"""Consistent error responses and per-request context.

Every error a client sees has the same shape:

    {"error": {"code": "...", "message": "...", "request_id": "..."}}

Unexpected exceptions are logged in full on the server, but the client only gets
a generic message and the request id to quote when reporting the problem; no
stack traces, exception text or configuration values leave the server.
"""

import logging
import re
import uuid
from time import perf_counter
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.exceptions import AppError

logger = logging.getLogger("app.request")

REQUEST_ID_HEADER = "X-Request-ID"
# Accept a caller-supplied id only if it is short and safe to put in logs.
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_GENERIC_MESSAGE = "An unexpected error occurred. Quote the request_id when reporting it."

_STATUS_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    429: "rate_limited",
}


def _request_id_from(scope: Scope) -> str:
    for name, value in scope.get("headers", []):
        if name.decode("latin-1").lower() == REQUEST_ID_HEADER.lower():
            candidate: str = value.decode("latin-1")
            if _SAFE_REQUEST_ID.match(candidate):
                return candidate
    return uuid.uuid4().hex


def get_request_id(request: Request) -> str:
    """The id assigned by RequestContextMiddleware (or 'unknown' outside it)."""
    return str(getattr(request.state, "request_id", "unknown"))


class RequestContextMiddleware:
    """Pure ASGI middleware: assigns a request id, echoes it, logs each request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _request_id_from(scope)
        scope.setdefault("state", {})["request_id"] = request_id
        status_code = 500  # stays 500 if the app raises before responding
        start = perf_counter()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                # Set, not append: error handlers may already have added it.
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            logger.info(
                "request completed",
                extra={
                    "request_id": request_id,
                    "method": scope["method"],
                    "path": scope["path"],
                    "status_code": status_code,
                    "duration_ms": round((perf_counter() - start) * 1000, 2),
                },
            )


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
) -> JSONResponse:
    request_id = get_request_id(request)
    body: dict[str, Any] = {"code": code, "message": message, "request_id": request_id}
    if details:
        body["details"] = details
    return JSONResponse(
        status_code=status_code,
        content={"error": body},
        headers={REQUEST_ID_HEADER: request_id},
    )


async def http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    if exc.status_code >= 500:
        # Server-side HTTP errors get the same generic message as crashes.
        return error_response(request, exc.status_code, "internal_error", _GENERIC_MESSAGE)
    message = exc.detail if isinstance(exc.detail, str) else "Request failed."
    code = _STATUS_CODES.get(exc.status_code, "http_error")
    response = error_response(request, exc.status_code, code, message)
    if exc.headers:
        response.headers.update(exc.headers)
    return response


async def validation_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    # Report where and why validation failed, but never echo the submitted input back.
    details = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type", "")}
        for err in exc.errors()
    ]
    return error_response(
        request, 422, "validation_error", "Request validation failed.", details=details
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # Full traceback goes to the server log only.
    logging.getLogger("app.errors").error(
        "unhandled exception",
        exc_info=exc,
        extra={"request_id": get_request_id(request), "path": request.url.path},
    )
    return error_response(request, 500, "internal_error", _GENERIC_MESSAGE)


async def app_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Expected, typed application errors: their message is written for clients."""
    assert isinstance(exc, AppError)
    return error_response(request, exc.status_code, exc.code, exc.message)


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
