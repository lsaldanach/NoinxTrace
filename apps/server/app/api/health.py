"""Anonymous probes and lifecycle for the separate operator listener."""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter

from alembic.script import ScriptDirectory
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette._utils import get_route_path
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.metrics import Metrics, MetricsListener
from app.core.settings import load_metrics_settings

logger = logging.getLogger("noinxtrace.health")
_PROBE_PATHS = frozenset({"/healthz", "/readyz"})
_MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
_READINESS_TIMEOUT_SECONDS = 2
_SCHEMA_QUERY = text("SELECT version_num FROM public.alembic_version LIMIT 2")


def _code_head() -> str | None:
    try:
        return ScriptDirectory(str(_MIGRATIONS)).get_current_head()
    except Exception:  # noqa: BLE001 - fail closed even for a broken migration script
        return None


@asynccontextmanager
async def _operator_lifespan(app: FastAPI):
    settings = app.state.metrics_settings
    listener = None
    try:
        if settings.port is not None:
            listener = MetricsListener(
                (settings.host, settings.port), app.state.metrics
            )
            try:
                listener.start()
            except BaseException:
                listener.server_close()
                listener = None
                raise
            app.state.metrics_listener = listener
        yield
    finally:
        try:
            if listener is not None:
                await asyncio.to_thread(listener.stop)
        finally:
            await app.state.readiness_check.drain()


router = APIRouter(lifespan=_operator_lifespan)


@router.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
async def liveness() -> PlainTextResponse:
    return PlainTextResponse("ok")


class _ReadinessCheck:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], head: str | None):
        self.sessions = sessions
        self.head = head
        self._in_flight: asyncio.Task[bool] | None = None

    async def ready(self) -> bool:
        if self._in_flight is None or self._in_flight.done():
            self._in_flight = asyncio.create_task(self._check())
        # A disconnected client must not cancel a shared database probe.
        return await asyncio.shield(self._in_flight)

    async def drain(self) -> None:
        if self._in_flight is not None:
            await self._in_flight

    async def _schema_matches(self, head: str) -> bool:
        async with self.sessions() as db:
            result = await db.execute(_SCHEMA_QUERY)
            return result.scalars().all() == [head]

    async def _check(self) -> bool:
        reason = "schema_head_unavailable"
        if self.head is not None:
            try:
                if await asyncio.wait_for(
                    self._schema_matches(self.head), timeout=_READINESS_TIMEOUT_SECONDS
                ):
                    return True
                reason = "schema_revision_mismatch"
            except Exception:  # noqa: BLE001 - never expose probe failures or tracebacks
                reason = "schema_probe_failed"
        logger.warning(reason)
        return False


@router.api_route("/readyz", methods=["GET", "HEAD"], include_in_schema=False)
async def readiness(request: Request) -> PlainTextResponse:
    if await request.app.state.readiness_check.ready():
        return PlainTextResponse("ready")
    return PlainTextResponse("unavailable", status_code=503)


class _OperationalMiddleware:
    def __init__(self, app: ASGIApp, metrics: Metrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if get_route_path(scope).rstrip("/") in _PROBE_PATHS:
            await self._send_probe(scope, receive, send)
            return
        started = perf_counter()
        try:
            await self.app(scope, receive, send)
        finally:
            self.metrics.request_duration.observe(perf_counter() - started)

    async def _send_probe(self, scope: Scope, receive: Receive, send: Send) -> None:
        replaced = False

        async def send_probe(message: Message) -> None:
            nonlocal replaced
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = Headers(scope=message)
                if status not in {200, 503} or headers.get(
                    "content-type", ""
                ).startswith("application/json"):
                    # Preserve host and method rejections. Avoid redirecting a
                    # probe URL, which could echo its host and query string.
                    replaced = True
                    safe_headers = {"Cache-Control": "no-store"}
                    if "allow" in headers:
                        safe_headers["Allow"] = headers["allow"]
                    response = PlainTextResponse(
                        "unavailable",
                        status_code=404 if 300 <= status < 400 else status,
                        headers=safe_headers,
                    )
                    await response(scope, receive, send)
                    return
                del MutableHeaders(scope=message)["X-Request-ID"]
            if not replaced:
                await send(message)

        await self.app(scope, receive, send_probe)


def install(app: FastAPI) -> None:
    factory = app.state.context.session_factory
    metrics = Metrics(getattr(factory, "kw", {}).get("bind"))
    app.state.metrics = metrics
    app.state.metrics_settings = load_metrics_settings()
    app.state.readiness_check = _ReadinessCheck(factory, _code_head())
    app.add_middleware(_OperationalMiddleware, metrics=metrics)
    app.include_router(router)
