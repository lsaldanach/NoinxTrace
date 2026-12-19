"""HTTP entry point for authenticated, bounded v1 span batches."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.concurrency import run_in_threadpool

from app.api.http import ApiError, request_id_of
from app.api.v1.deps import IngestPrincipal, get_context, ingest_principal
from app.ingest.decode import MAX_BODY_BYTES, check_representation, decode
from app.ingest.errors import IngestError, payload_too_large
from app.ingest.quota import IngestQuota
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch, validate_batch


def _temporarily_unavailable() -> ApiError:
    return ApiError(503, "temporarily_unavailable", headers={"Retry-After": "5"})


class IngestRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_outage(request: Request):
            # The same response covers credential verification and span commit.
            try:
                return await handle(request)
            except ApiError as error:
                request.app.state.metrics.rejected(error.code)
                raise
            except (DBAPIError, PoolTimeoutError, OSError):
                request.app.state.metrics.rejected("temporarily_unavailable")
                raise _temporarily_unavailable() from None
            except Exception:
                # The outer HTTP error handler uses the same stable code for 500.
                request.app.state.metrics.rejected("temporarily_unavailable")
                raise

        return handle_outage


router = APIRouter(prefix="/v1", route_class=IngestRoute)


async def get_quota(request: Request) -> IngestQuota:
    # One app per worker. Initialization and consumption do not await.
    if not hasattr(request.app.state, "ingest_quota"):
        request.app.state.ingest_quota = IngestQuota(
            get_context(request).settings.ingest_quota
        )
    return request.app.state.ingest_quota


async def _read_body(request: Request) -> bytearray:
    declared = request.headers.get("content-length", "").lstrip("0")
    limit = str(MAX_BODY_BYTES)
    if (
        declared.isascii()
        and declared.isdecimal()
        and (
            len(declared) > len(limit)
            or (len(declared) == len(limit) and declared > limit)
        )
    ):
        raise payload_too_large()

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise payload_too_large()
        body.extend(chunk)
    return body


def _parse_batch(body: bytearray) -> Batch:
    return validate_batch(decode(body))


@router.post("/ingest")
async def ingest(
    request: Request,
    principal: Annotated[IngestPrincipal, Depends(ingest_principal)],
    quota: Annotated[IngestQuota, Depends(get_quota)],
) -> JSONResponse:
    context = get_context(request)
    limits = context.settings.ingest_limits
    if not hasattr(request.app.state, "ingest_slots"):
        request.app.state.ingest_slots = asyncio.Semaphore(limits.max_in_flight)
    slots = request.app.state.ingest_slots
    # Reject immediately. An available semaphore acquires without yielding.
    if slots.locked():
        raise _temporarily_unavailable()
    try:
        async with slots:
            retry_after = quota.take(principal.project_id, principal.key_id)
            if retry_after is not None:
                raise ApiError(
                    429, "rate_limited", headers={"Retry-After": str(retry_after)}
                )
            check_representation(
                request.headers.getlist("content-type"),
                request.headers.getlist("content-encoding"),
            )
            try:
                body = await asyncio.wait_for(
                    _read_body(request), timeout=limits.body_timeout_seconds
                )
            except asyncio.TimeoutError:  # noqa: UP041 - distinct on Python 3.10
                raise _temporarily_unavailable() from None
            batch = await run_in_threadpool(_parse_batch, body)
            acknowledgement = await commit_batch(
                context.session_factory, principal.project_id, batch
            )
    except IngestError as error:
        if error.pointer is None:
            raise ApiError(error.status, error.code) from None
        request.app.state.metrics.rejected(error.code)
        return JSONResponse(
            {
                "code": error.code,
                "request_id": request_id_of(request),
                "pointer": error.pointer,
            },
            status_code=error.status,
        )
    request.app.state.metrics.committed(acknowledgement)
    return JSONResponse(acknowledgement)
