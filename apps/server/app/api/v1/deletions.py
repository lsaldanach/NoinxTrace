"""Project-admin requests to delete an ingested trace."""

from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError

from app.api.http import ApiError, forbidden, unauthenticated
from app.api.v1.deps import ProjectAccess, get_context, project_access
from app.api.v1.read_access import not_found
from app.core.authorization import Action
from app.ingest.search_text import lock_search_project

router = APIRouter(prefix="/v1/projects")
_purge_access = project_access(Action.PURGE_DATA)


@router.delete("/{project_id}/traces/{trace_id}")
async def delete_trace(
    trace_id: str,
    request: Request,
    access: Annotated[ProjectAccess, Depends(_purge_access)],
) -> JSONResponse:
    try:
        parsed = UUID(trace_id)
    except ValueError:
        raise not_found() from None
    context = get_context(request)
    try:
        async with context.session_factory.begin() as db:
            await db.execute(sa.text("SET LOCAL statement_timeout = '2s'"))
            # Recheck the session after waiting for prior writers. The owner
            # function checks current admin membership at the mutation.
            await lock_search_project(db, access.project_id, shared=False)
            actor = await context.sessions.authenticate(db, access.auth.token)
            if actor is None:
                raise unauthenticated()
            result = await db.scalar(
                sa.select(
                    sa.func.public.request_trace_deletion(
                        access.project_id,
                        parsed,
                        actor.principal_id,
                    )
                )
            )
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != "57014":
            raise
        raise ApiError(
            503, "temporarily_unavailable", headers={"Retry-After": "5"}
        ) from None
    if result == "forbidden":
        raise forbidden()
    if result != "accepted":
        raise not_found()
    return JSONResponse({"status": "accepted"}, status_code=202)
