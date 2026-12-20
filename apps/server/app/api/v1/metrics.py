"""Dashboard usage and timing metrics for authorized projects."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.api.http import ApiError
from app.api.v1.deps import ProjectAccess, get_context
from app.api.v1.read_access import not_found, read_transaction, summary_access
from app.read import metrics as repository
from app.read.cursors import UTC
from app.read.filters import trace_filters

router = APIRouter(prefix="/v1")
_TIME_KEYS = {"started_from", "started_before"}
_KEYS = _TIME_KEYS | {"project_id", "trace_id"}


@router.get("/metrics")
async def metrics(
    request: Request,
    access: Annotated[ProjectAccess, Depends(summary_access)],
) -> JSONResponse:
    query = request.query_params
    if len(query.multi_items()) != len(query) or query.keys() - _KEYS:
        raise ApiError(400, "malformed_json")
    try:
        raw_id = query.get("trace_id")
        if raw_id is None:
            trace_id = None
            window = trace_filters(query).window(datetime.now(UTC))
        else:
            if query.keys() & _TIME_KEYS:
                raise ValueError("trace and time filters are mutually exclusive")
            trace_id = UUID(raw_id)
            window = None
    except ValueError:
        raise ApiError(400, "malformed_json") from None

    try:
        async with read_transaction(get_context(request)) as db:
            result = await repository.trace_metrics(
                db, access.project_id, trace_id, window
            )
    except repository.MetricsTooLarge:
        raise ApiError(413, "payload_too_large") from None
    if trace_id is not None and result["trace_count"] == 0:
        raise not_found()
    return JSONResponse(result)
