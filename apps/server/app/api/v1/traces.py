"""Project-scoped dashboard trace listing and span inspection."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.http import ApiError
from app.api.v1.deps import (
    AppContext,
    DashboardAuth,
    ProjectAccess,
    dashboard_session,
    get_context,
    project_access,
)
from app.core.authorization import Action
from app.read import repository
from app.read.cursors import UTC, Cursor, decode_cursor, encode_cursor
from app.read.filters import MAX_QUERY_BYTES, page_args, trace_filters

router = APIRouter(prefix="/v1/traces")
_read_summaries = project_access(Action.READ_SUMMARIES)


def _not_found() -> ApiError:
    return ApiError(404, "forbidden")


async def _trace_access(
    request: Request,
    auth: Annotated[DashboardAuth, Depends(dashboard_session)],
) -> ProjectAccess:
    if len(request.scope["query_string"]) > MAX_QUERY_BYTES:
        raise ApiError(400, "malformed_json")
    try:
        return await _read_summaries(
            request.query_params.get("project_id", ""), request, auth
        )
    except ApiError as error:
        if error.status != 403:
            raise
        raise _not_found() from None


@asynccontextmanager
async def _read_transaction(context: AppContext) -> AsyncIterator[AsyncSession]:
    try:
        async with context.session_factory() as db, db.begin():
            # Keep the trace aggregate, graph and span page on one snapshot.
            await db.execute(
                sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            await db.execute(sa.text("SET LOCAL statement_timeout = '2s'"))
            yield db
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != "57014":
            raise
        raise ApiError(
            503, "temporarily_unavailable", headers={"Retry-After": "5"}
        ) from None


@router.get("")
async def list_traces(
    request: Request,
    access: Annotated[ProjectAccess, Depends(_trace_access)],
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
    async with _read_transaction(context) as db:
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
    access: Annotated[ProjectAccess, Depends(_trace_access)],
) -> JSONResponse:
    try:
        parsed = UUID(trace_id)
    except ValueError:
        raise _not_found() from None
    context = get_context(request)
    scope = f"spans:{access.project_id}:{parsed}"
    try:
        limit, token = page_args(request.query_params, listing=False)
        cursor = (
            decode_cursor(context.peppers, scope, token) if token is not None else None
        )
    except ValueError:
        raise ApiError(400, "malformed_json") from None

    async with _read_transaction(context) as db:
        result = await repository.trace_detail(
            db,
            access.project_id,
            parsed,
            cursor.position if cursor is not None else None,
            limit,
        )
    if result is None:
        raise _not_found()
    detail, last = result
    detail["next_cursor"] = (
        encode_cursor(context.peppers, scope, Cursor(last))
        if last is not None
        else None
    )
    return JSONResponse(detail)
