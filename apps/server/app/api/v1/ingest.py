"""HTTP entry point for authenticated, bounded v1 span batches."""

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
from app.ingest.quota import IngestQuota, ProjectTokenBucket
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch, validate_batch


class IngestRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_outage(request: Request):
            # The same response covers credential verification and span commit.
            try:
                return await handle(request)
            except (DBAPIError, PoolTimeoutError, OSError):
                raise ApiError(
                    503, "temporarily_unavailable", headers={"Retry-After": "5"}
                ) from None

        return handle_outage


router = APIRouter(prefix="/v1", route_class=IngestRoute)


async def get_quota(request: Request) -> IngestQuota:
    # The process owns the bucket. Initialization and consumption do not await.
    if not hasattr(request.app.state, "ingest_quota"):
        settings = get_context(request).settings.ingest_quota
        request.app.state.ingest_quota = ProjectTokenBucket(
            settings.burst, settings.per_minute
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
    retry_after = quota.take(principal.project_id)
    if retry_after is not None:
        raise ApiError(429, "rate_limited", headers={"Retry-After": str(retry_after)})

    try:
        check_representation(
            request.headers.getlist("content-type"),
            request.headers.getlist("content-encoding"),
        )
        body = await _read_body(request)
        batch = await run_in_threadpool(_parse_batch, body)
        acknowledgement = await commit_batch(
            get_context(request).session_factory, principal.project_id, batch
        )
    except IngestError as error:
        if error.pointer is None:
            raise ApiError(error.status, error.code) from None
        return JSONResponse(
            {
                "code": error.code,
                "request_id": request_id_of(request),
                "pointer": error.pointer,
            },
            status_code=error.status,
        )
    return JSONResponse(acknowledgement)
