"""Optional OTLP/HTTP entry point for the v1 ingestion service."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from app.api.http import ApiError, request_id_of
from app.api.v1.deps import IngestPrincipal, get_context, ingest_principal
from app.api.v1.ingest import (
    IngestRoute,
    _read_body,
    _temporarily_unavailable,
    get_quota,
)
from app.ingest.decode import check_representation
from app.ingest.errors import IngestError
from app.ingest.otlp_mapping import decode_json, decode_protobuf, map_batch
from app.ingest.quota import IngestQuota
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch, validate_batch

router = APIRouter(prefix="/otlp/v1", route_class=IngestRoute)
PROTOBUF = "application/x-protobuf"


def _is_protobuf(request: Request) -> bool:
    content_types = request.headers.getlist("content-type")
    encodings = request.headers.getlist("content-encoding")
    if len(content_types) == 1 and content_types[0].strip(" \t").lower() == PROTOBUF:
        # Apply NT-09's encoding gate to both representations.
        check_representation(["application/json"], encodings)
        return True
    check_representation(content_types, encodings)
    return False


def _parse_batch(body: bytearray, protobuf: bool) -> Batch:
    data = decode_protobuf(body) if protobuf else decode_json(body)
    return validate_batch(map_batch(data, protobuf=protobuf))


@router.post("/traces")
async def export_traces(
    request: Request,
    principal: Annotated[IngestPrincipal, Depends(ingest_principal)],
    quota: Annotated[IngestQuota, Depends(get_quota)],
) -> Response:
    context = get_context(request)
    limits = context.settings.ingest_limits
    if not hasattr(request.app.state, "ingest_slots"):
        request.app.state.ingest_slots = asyncio.Semaphore(limits.max_in_flight)
    slots = request.app.state.ingest_slots
    if slots.locked():
        raise _temporarily_unavailable()
    try:
        async with slots:
            retry_after = quota.take(principal.project_id, principal.key_id)
            if retry_after is not None:
                raise ApiError(
                    429, "rate_limited", headers={"Retry-After": str(retry_after)}
                )
            protobuf = _is_protobuf(request)
            try:
                body = await asyncio.wait_for(
                    _read_body(request), timeout=limits.body_timeout_seconds
                )
            except asyncio.TimeoutError:  # noqa: UP041 - distinct on Python 3.10
                raise _temporarily_unavailable() from None
            batch = await run_in_threadpool(_parse_batch, body, protobuf)
            await commit_batch(context.session_factory, principal.project_id, batch)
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
    # ExportTraceServiceResponse with no partial_success. Send it after commit.
    return Response(media_type=PROTOBUF) if protobuf else JSONResponse({})
