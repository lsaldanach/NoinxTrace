"""Project administrator routes for ingest keys.

The routes call ``IngestKeyService``; they store no credential themselves. Only
create and rotate return a key, once. Every route resolves the project from the
session's membership, never from the body.
"""

import logging
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.api.http import (
    ApiError,
    forbidden,
    outcome_unknown,
    read_json,
    request_id_of,
)
from app.api.v1.deps import ProjectAccess, get_context, project_access
from app.core.authorization import Action
from app.core.ingest_keys import (
    IngestKeyInfo,
    IngestKeyNotFound,
    IngestKeyStateError,
    IssuedIngestKey,
    key_prefix,
)

logger = logging.getLogger("noinxtrace.ingest_keys")
router = APIRouter(prefix="/v1/projects/{project_id}/ingest-keys")

KeyAdmin = Annotated[ProjectAccess, Depends(project_access(Action.MANAGE_KEYS))]


class CreateKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expires_at: AwareDatetime | None = None


class RotateKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overlap_seconds: int | None = Field(default=None, ge=0, le=30 * 86400)
    expires_at: AwareDatetime | None = None


def _record(request: Request, access: ProjectAccess, action: str, key: str) -> None:
    """Log a committed key change with its actor. Never the key itself."""
    logger.info(
        "ingest key %s phase=committed key=%s project=%s principal=%s request_id=%s",
        action,
        key_prefix(key),
        access.project_id,
        access.auth.principal.principal_id,
        request_id_of(request),
    )


def _metadata(info: IngestKeyInfo) -> dict:
    return {
        "public_id": info.public_id,
        "project_id": str(info.project_id),
        "created_at": info.created_at.isoformat(),
        "expires_at": info.expires_at.isoformat() if info.expires_at else None,
        "last_used_at": info.last_used_at.isoformat() if info.last_used_at else None,
        "revoked_at": info.revoked_at.isoformat() if info.revoked_at else None,
        "rotated_at": info.rotated_at.isoformat() if info.rotated_at else None,
    }


def _issued(issued: IssuedIngestKey) -> JSONResponse:
    # The only response that carries a key. The middleware marks it no-store.
    return JSONResponse(_metadata(issued.info) | {"key": issued.key}, status_code=201)


@router.post("")
async def create_key(request: Request, access: KeyAdmin) -> JSONResponse:
    context = get_context(request)
    body = await read_json(request, CreateKeyBody, allow_empty=True)
    try:
        # A repeat after a lost commit would leave a second active key.
        with outcome_unknown(request):
            async with context.session_factory() as db, db.begin():
                issued = await context.ingest_keys.create(
                    db, access.project_id, expires_at=body.expires_at
                )
    except ValueError:
        raise ApiError(400, "malformed_json") from None
    _record(request, access, "created", issued.info.public_id)
    return _issued(issued)


@router.get("")
async def list_keys(request: Request, access: KeyAdmin) -> JSONResponse:
    context = get_context(request)
    async with context.session_factory() as db, db.begin():
        keys = await context.ingest_keys.list_keys(db, access.project_id)
    return JSONResponse({"keys": [_metadata(info) for info in keys]})


@router.post("/{public_id}/rotate")
async def rotate_key(
    request: Request, public_id: str, access: KeyAdmin
) -> JSONResponse:
    context = get_context(request)
    body = await read_json(request, RotateKeyBody, allow_empty=True)
    overlap = (
        timedelta(seconds=body.overlap_seconds)
        if body.overlap_seconds is not None
        else None
    )
    try:
        # After a lost commit the old key is already expiring and the successor
        # was never shown, so the caller has to look before acting again.
        with outcome_unknown(request):
            async with context.session_factory() as db, db.begin():
                issued = await context.ingest_keys.rotate(
                    db,
                    access.project_id,
                    public_id,
                    overlap=overlap,
                    expires_at=body.expires_at,
                )
    except IngestKeyNotFound:
        # A key of another project looks the same as one that does not exist.
        raise forbidden() from None
    except IngestKeyStateError:
        raise ApiError(409, "forbidden") from None
    except ValueError:
        raise ApiError(400, "malformed_json") from None
    _record(request, access, "rotated", public_id)
    return _issued(issued)


@router.post("/{public_id}/revoke")
async def revoke_key(
    request: Request, public_id: str, access: KeyAdmin
) -> JSONResponse:
    context = get_context(request)
    try:
        async with context.session_factory() as db, db.begin():
            info = await context.ingest_keys.revoke(db, access.project_id, public_id)
    except IngestKeyNotFound:
        raise forbidden() from None
    _record(request, access, "revoked", public_id)
    return JSONResponse(_metadata(info))
