"""Shared authorization and snapshot policy for dashboard reads."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import sqlalchemy as sa
from fastapi import Depends, Request
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.http import ApiError
from app.api.v1.deps import (
    AppContext,
    DashboardAuth,
    ProjectAccess,
    dashboard_session,
    project_access,
)
from app.core.authorization import Action
from app.read.filters import MAX_QUERY_BYTES

_read_summaries = project_access(Action.READ_SUMMARIES)


def not_found() -> ApiError:
    return ApiError(404, "forbidden")


async def summary_access(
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
        raise not_found() from None


@asynccontextmanager
async def read_transaction(context: AppContext) -> AsyncIterator[AsyncSession]:
    try:
        async with context.session_factory() as db, db.begin():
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
