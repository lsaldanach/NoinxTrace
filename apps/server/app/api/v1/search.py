"""Scoped full-text search over permitted prompt and response text."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.api.http import ApiError, read_json_bytes
from app.api.v1.deps import ProjectAccess, get_context
from app.api.v1.read_access import content_access, not_found, read_transaction
from app.read import search
from app.read.cursors import UTC, Cursor, decode_cursor, encode_cursor
from app.read.limits import ProjectBusy

router = APIRouter(prefix="/v1/traces")


@router.post("/search")
async def search_traces(
    request: Request,
    access: Annotated[ProjectAccess, Depends(content_access)],
) -> JSONResponse:
    """Terms travel only in the body. The query string carries the project alone.

    Nothing here logs, echoes or stores the body, the terms or a snippet.
    """
    query = request.query_params
    if len(query.multi_items()) != 1 or query.keys() != {"project_id"}:
        raise ApiError(400, "malformed_json")
    context = get_context(request)
    body = await read_json_bytes(request)
    try:
        params = search.parse_search(body)
        scope = params.cursor_scope(access.project_id)
        cursor = (
            decode_cursor(context.peppers, scope, params.cursor)
            if params.cursor is not None
            else None
        )
    except ValueError:
        raise ApiError(400, "malformed_json") from None

    uses_default_window = (
        params.filters.started_from is None and params.filters.started_before is None
    )
    anchor = (cursor.window_end if cursor is not None else None) or datetime.now(UTC)
    # The caller is authorized for this project, so a stranger can neither probe
    # nor use up another project's share. Refuse before any query runs.
    limiter = request.app.state.read_limiter
    try:
        with limiter.slot(access.project_id):
            async with read_transaction(context) as db:
                result = await search.search_spans(
                    db,
                    access.project_id,
                    params.filters.window(anchor),
                    params,
                    cursor.position if cursor is not None else None,
                )
    except ProjectBusy:
        raise ApiError(429, "rate_limited", headers={"Retry-After": "1"}) from None
    except search.InvalidTerm:
        raise ApiError(400, "malformed_json") from None
    if result is None:
        raise not_found()
    hits, last = result
    next_cursor = (
        encode_cursor(
            context.peppers,
            scope,
            Cursor(last, anchor if uses_default_window else None),
        )
        if last is not None
        else None
    )
    return JSONResponse({"hits": hits, "next_cursor": next_cursor})
