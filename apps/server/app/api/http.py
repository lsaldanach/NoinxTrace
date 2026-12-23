"""Shared HTTP plumbing: error bodies, request IDs, response headers, JSON bodies."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ValidationError
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.db.errors import is_database_unavailable

logger = logging.getLogger("noinxtrace.http")

MAX_BODY_BYTES = 8192


class ApiError(Exception):
    """An error with a stable v1 code. It carries no detail beyond the code."""

    def __init__(
        self, status: int, code: str, *, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.headers = headers or {}


def unauthenticated(*, bearer: bool = False) -> ApiError:
    """The one 401 for every authentication failure, on both surfaces."""
    headers = {"WWW-Authenticate": "Bearer"} if bearer else None
    return ApiError(401, "unauthenticated", headers=headers)


def forbidden() -> ApiError:
    return ApiError(403, "forbidden")


def request_id_of(request: Request) -> str:
    state = request.scope.get("state")
    if isinstance(state, dict) and "request_id" in state:
        return state["request_id"]
    return str(uuid4())


def error_response(request: Request, error: ApiError) -> JSONResponse:
    return JSONResponse(
        {"code": error.code, "request_id": request_id_of(request)},
        status_code=error.status,
        headers={"Cache-Control": "no-store", **error.headers},
    )


@contextmanager
def outcome_unknown(request: Request) -> Iterator[None]:
    """Report an outage without ``Retry-After`` where a repeat is not safe.

    Either a provider may already have been billed, or a commit may have issued a
    credential whose secret was never returned.
    """
    try:
        yield
    except Exception as error:
        if not is_database_unavailable(error):
            raise
        logger.error(
            "database unavailable, outcome unknown request_id=%s type=%s",
            request_id_of(request),
            type(error).__name__,
        )
        raise ApiError(503, "temporarily_unavailable") from None


class RequestContextMiddleware:
    """Assign a server-side request ID and mark every response private.

    Authenticated responses must never reach a shared cache or the browser's
    history cache, so the header applies to every response of the application.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = str(uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Request-ID"] = request_id
                headers["X-Content-Type-Options"] = "nosniff"
            await send(message)

        await self.app(scope, receive, send_with_headers)


class UnhandledErrorMiddleware:
    """Turn any uncaught exception into a contract error, and never re-raise.

    An unavailable database is a retryable 503. Everything else is a 500.

    Starlette's own outermost handler re-raises after it answers, so the ASGI
    server would log a traceback whose text can carry request values. This
    middleware logs only the exception type and the request ID. If the response
    has already started it sends nothing more and simply returns, which closes
    the exchange without a second response.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as error:  # noqa: BLE001 - nothing may escape with its text
            request = Request(scope)
            unavailable = is_database_unavailable(error)
            logger.error(
                "%s request_id=%s type=%s",
                "database unavailable" if unavailable else "unhandled error",
                request_id_of(request),
                type(error).__name__,
            )
            if started:
                return
            failure = (
                ApiError(503, "temporarily_unavailable", headers={"Retry-After": "5"})
                if unavailable
                else ApiError(500, "temporarily_unavailable")
            )
            response = error_response(request, failure)
            await response(scope, receive, send)


class ContractTrustedHostMiddleware(TrustedHostMiddleware):
    """Reject a ``Host`` header outside the allowed set with the contract's 403.

    Matching is exact on the lowercase host name (a port is ignored and IPv6
    literals are compared without brackets). It never reads ``X-Forwarded-*``.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: list[str]) -> None:
        super().__init__(app, allowed_hosts=allowed_hosts)
        self.exact_hosts = frozenset(host.lower() for host in allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = Headers(scope=scope).get("host", "").strip().lower()
        if host.startswith("["):
            host = host[1:].split("]", 1)[0]
        else:
            host = host.split(":", 1)[0]
        if host in self.exact_hosts:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http":
            response = error_response(Request(scope), forbidden())
            await response(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008})


async def read_json_bytes(
    request: Request, *, max_bytes: int = MAX_BODY_BYTES
) -> bytes:
    """Read a bounded JSON body after authentication, without parsing it."""
    declared = request.headers.get("content-length")
    if declared is not None:
        digits = declared.lstrip("0") or "0"
        if (
            not declared.isascii()
            or not declared.isdecimal()
            or len(digits) > len(str(max_bytes))
            or int(digits) > max_bytes
        ):
            raise ApiError(413, "payload_too_large")
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "application/json":
        raise ApiError(415, "unsupported_media_type")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise ApiError(413, "payload_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


async def read_json[Model: BaseModel](
    request: Request, model: type[Model], *, allow_empty: bool = False
) -> Model:
    """Read a small JSON body after authentication. Details are never echoed."""
    declared = request.headers.get("content-length")
    if declared is not None and (
        not declared.isdigit() or int(declared) > MAX_BODY_BYTES
    ):
        raise ApiError(413, "payload_too_large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large")
        chunks.append(chunk)
    body = b"".join(chunks)
    if not body and allow_empty:
        return model()
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "application/json":
        raise ApiError(415, "unsupported_media_type")
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise ApiError(400, "malformed_json") from None


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, error: ApiError) -> Response:
        return error_response(request, error)

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, error: RequestValidationError):
        # The default body echoes the rejected input, which could be a secret.
        return error_response(request, ApiError(400, "malformed_json"))
