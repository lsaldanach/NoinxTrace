"""Shared authorization and snapshot policy for dashboard reads."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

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
    get_context,
    project_access,
)
from app.core.authorization import Action, Credential, is_allowed
from app.read.filters import MAX_QUERY_BYTES
from app.read.search import search_enabled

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


async def content_access(
    request: Request,
    auth: Annotated[DashboardAuth, Depends(dashboard_session)],
) -> ProjectAccess:
    """Authorize reads of captured text: operator or admin on an opted-in project.

    A viewer, a stranger, an unknown project and a project without the opt-in all
    get the same 404, so the response never says which condition failed.
    """
    if len(request.scope["query_string"]) > MAX_QUERY_BYTES:
        raise ApiError(400, "malformed_json")
    context = get_context(request)
    try:
        project_id = UUID(request.query_params.get("project_id", ""))
    except ValueError:
        raise not_found() from None
    async with context.session_factory() as db, db.begin():
        role = await context.sessions.role_in_project(
            db, auth.principal.principal_id, project_id
        )
        opted_in = role is not None and await search_enabled(db, project_id)
    if role is None or not is_allowed(
        Action.READ_CONTENT, Credential.SESSION, role, condition_met=opted_in
    ):
        raise not_found()
    return ProjectAccess(auth, project_id, role)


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
