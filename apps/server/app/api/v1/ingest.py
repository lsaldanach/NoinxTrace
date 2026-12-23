"""HTTP entry point for authenticated, bounded v1 span batches."""

import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

from app.api.http import ApiError, request_id_of
from app.api.v1.deps import IngestPrincipal, get_context, ingest_principal
from app.db.admission import AdmissionBusy, held_slot, ingest_project_slots
from app.db.errors import is_database_unavailable
from app.ingest.decode import MAX_BODY_BYTES, check_representation, decode
from app.ingest.errors import IngestError, payload_too_large
from app.ingest.quota import IngestQuota
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch, validate_batch


def _temporarily_unavailable() -> ApiError:
    return ApiError(503, "temporarily_unavailable", headers={"Retry-After": "5"})


# A demoted server, write conflicts and time limits: an identical batch can pass
# later, so the SDK must keep it.
_RETRYABLE_STATES = frozenset({"25006", "40001", "40P01", "55P03", "57014"})


def _retryable(error: Exception) -> bool:
    state = getattr(getattr(error, "orig", None), "sqlstate", None)
    return (
        isinstance(error, OSError)
        or state in _RETRYABLE_STATES
        or is_database_unavailable(error)
    )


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
            except Exception as error:
                # The outer HTTP error handler uses the same stable code for 500.
                request.app.state.metrics.rejected("temporarily_unavailable")
                if _retryable(error):
                    raise _temporarily_unavailable() from None
                raise

        return handle_outage


router = APIRouter(prefix="/v1", route_class=IngestRoute)


async def get_quota(request: Request) -> IngestQuota:
    context = get_context(request)
    return IngestQuota(context.settings.ingest_quota, context.session_factory)


@asynccontextmanager
async def ingest_admission(
    request: Request, principal: IngestPrincipal, quota: IngestQuota
):
    limits = get_context(request).settings.ingest_limits
    try:
        # Both slots come before the quota, so one project's requests, including
        # those about to get 429, cannot occupy everything others need.
        async with held_slot(
            request.app.state.admission_sessions,
            (
                f"ingest:{principal.project_id}",
                ingest_project_slots(limits.max_in_flight),
            ),
            ("ingest", limits.max_in_flight),
        ):
            retry_after = await quota.take(principal.project_id, principal.key_id)
            if retry_after is not None:
                raise ApiError(
                    429, "rate_limited", headers={"Retry-After": str(retry_after)}
                )
            yield
    except AdmissionBusy:
        raise _temporarily_unavailable() from None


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
    try:
        async with ingest_admission(request, principal, quota):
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
                context.session_factory,
                principal.project_id,
                batch,
                request.app.state.metrics,
                context.keyring,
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
