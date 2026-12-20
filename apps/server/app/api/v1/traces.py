"""Project-scoped dashboard trace listing and span inspection."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.api.http import ApiError
from app.api.v1.deps import ProjectAccess, get_context
from app.api.v1.read_access import not_found, read_transaction, summary_access
from app.read import repository
from app.read.cursors import UTC, Cursor, decode_cursor, encode_cursor
from app.read.filters import page_args, trace_filters

router = APIRouter(prefix="/v1/traces")


@router.get("")
async def list_traces(
    request: Request,
    access: Annotated[ProjectAccess, Depends(summary_access)],
) -> JSONResponse:
    context = get_context(request)
    try:
        limit, token = page_args(request.query_params, listing=True)
        filters = trace_filters(request.query_params)
        scope = filters.cursor_scope(access.project_id)
        cursor = (
            decode_cursor(context.peppers, scope, token) if token is not None else None
        )
    except ValueError:
        raise ApiError(400, "malformed_json") from None

    uses_default_window = (
        filters.started_from is None and filters.started_before is None
    )
    anchor = (cursor.window_end if cursor is not None else None) or datetime.now(UTC)
    async with read_transaction(context) as db:
        rows, last = await repository.list_traces(
            db,
            access.project_id,
            filters.window(anchor),
            filters,
            cursor.position if cursor is not None else None,
            limit,
        )
    next_cursor = (
        encode_cursor(
            context.peppers,
            scope,
            Cursor(last, anchor if uses_default_window else None),
        )
        if last is not None
        else None
    )
    return JSONResponse({"traces": rows, "next_cursor": next_cursor})


@router.get("/{trace_id}")
async def trace_detail(
    trace_id: str,
    request: Request,
    access: Annotated[ProjectAccess, Depends(summary_access)],
) -> JSONResponse:
    try:
        parsed = UUID(trace_id)
    except ValueError:
        raise not_found() from None
    context = get_context(request)
    scope = f"spans:{access.project_id}:{parsed}"
    try:
        limit, token = page_args(request.query_params, listing=False)
        cursor = (
            decode_cursor(context.peppers, scope, token) if token is not None else None
        )
    except ValueError:
        raise ApiError(400, "malformed_json") from None

    async with read_transaction(context) as db:
        result = await repository.trace_detail(
            db,
            access.project_id,
            parsed,
            cursor.position if cursor is not None else None,
            limit,
        )
    if result is None:
        raise not_found()
    detail, last = result
    detail["next_cursor"] = (
        encode_cursor(context.peppers, scope, Cursor(last))
        if last is not None
        else None
    )
    return JSONResponse(detail)
