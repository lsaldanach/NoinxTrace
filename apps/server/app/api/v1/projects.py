"""Project summary for authorized dashboard members."""

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.api.v1.deps import ProjectAccess, get_context, project_access
from app.core.authorization import Action
from app.db.models import Project

router = APIRouter(prefix="/v1/projects")


@router.get("/{project_id}")
async def project_summary(
    request: Request,
    access: Annotated[ProjectAccess, Depends(project_access(Action.READ_SUMMARIES))],
) -> JSONResponse:
    context = get_context(request)
    async with context.session_factory() as db, db.begin():
        name = await db.scalar(
            sa.select(Project.name).where(Project.id == access.project_id)
        )
    return JSONResponse(
        {"id": str(access.project_id), "name": name, "role": access.role.value}
    )
