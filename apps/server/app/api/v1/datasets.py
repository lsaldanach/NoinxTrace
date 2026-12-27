"""Dashboard endpoints for project dataset revisions."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app import datasets
from app.api.http import ApiError, outcome_unknown, read_json_bytes
from app.api.v1.deps import ProjectAccess, get_context
from app.api.v1.listing import list_position, next_cursor
from app.api.v1.read_access import (
    content_access,
    not_found,
    read_transaction,
    summary_access,
)
from app.core.authorization import Action, Credential, is_allowed
from app.dataset_validation import (
    MAX_BODY_BYTES,
    CaptureCase,
    DatasetRequest,
    RevisionRequest,
)
from app.ingest.decode import check_representation, decode
from app.ingest.errors import IngestError

router = APIRouter(prefix="/v1/datasets")
SummaryAccess = Annotated[ProjectAccess, Depends(summary_access)]


def _uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise not_found() from None


def _allows(action: Action, access: ProjectAccess, *, condition: bool = False) -> bool:
    return is_allowed(action, Credential.SESSION, access.role, condition_met=condition)


async def dataset_write_access(access: SummaryAccess) -> ProjectAccess:
    if not _allows(Action.CREATE_DATASET, access):
        raise not_found()
    return access


WriteAccess = Annotated[ProjectAccess, Depends(dataset_write_access)]


async def _body[Model: BaseModel](request: Request, model: type[Model]) -> Model:
    query = request.query_params
    if len(query.multi_items()) != 1 or query.keys() != {"project_id"}:
        raise ApiError(400, "malformed_json")
    try:
        check_representation(
            request.headers.getlist("content-type"),
            request.headers.getlist("content-encoding"),
        )
        return model.model_validate(
            decode(await read_json_bytes(request, max_bytes=MAX_BODY_BYTES))
        )
    except IngestError as error:
        code = "malformed_json" if error.code == "invalid_batch" else error.code
        raise ApiError(
            400 if error.code == "invalid_batch" else error.status, code
        ) from None
    except ValidationError:
        raise ApiError(400, "malformed_json") from None


@asynccontextmanager
async def _write_transaction(
    request: Request, access: ProjectAccess, *, retry_commit_timeout: bool = True
) -> AsyncIterator[AsyncSession]:
    context = get_context(request)
    committing = False
    try:
        async with context.session_factory() as db, db.begin():
            # The quota count must observe writes committed by the previous lock holder.
            await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            await db.execute(sa.text("SET LOCAL statement_timeout = '2s'"))
            role = await context.sessions.role_in_project(
                db, access.auth.principal.principal_id, access.project_id
            )
            if not is_allowed(Action.CREATE_DATASET, Credential.SESSION, role):
                raise not_found()
            yield db
            committing = True
    except datasets.DatasetQuotaExceeded:
        raise ApiError(429, "rate_limited", headers={"Retry-After": "5"}) from None
    except DBAPIError as error:
        state = getattr(error.orig, "sqlstate", None)
        if state == "40001":
            raise ApiError(409, "revision_conflict") from None
        if state == "57014" and (retry_commit_timeout or not committing):
            raise ApiError(
                503, "temporarily_unavailable", headers={"Retry-After": "5"}
            ) from None
        # A source projection deleted between selection and insertion behaves
        # like a source that was already absent.
        constraint = getattr(error.orig.__cause__, "constraint_name", None)
        if state == "23503" and constraint in {
            "fk_dataset_capture_content_input",
            "fk_dataset_capture_content_output",
        }:
            raise not_found() from None
        raise


@router.get("")
async def list_datasets(request: Request, access: SummaryAccess) -> JSONResponse:
    scope = f"datasets:{access.project_id}"
    limit, after = list_position(request, scope)
    async with read_transaction(get_context(request)) as db:
        rows, last = await datasets.list_datasets(db, access.project_id, after, limit)
    return JSONResponse(
        {"datasets": rows, "next_cursor": next_cursor(request, scope, last)}
    )


@router.post("")
async def create_dataset(request: Request, access: WriteAccess) -> JSONResponse:
    payload = await _body(request, DatasetRequest)
    with outcome_unknown(request):
        async with _write_transaction(
            request, access, retry_commit_timeout=False
        ) as db:
            dataset_id = await datasets.create_dataset(
                db, access.project_id, payload.name
            )
    return JSONResponse(
        {"dataset_id": str(dataset_id), "name": payload.name}, status_code=201
    )


@router.get("/{dataset_id}/revisions")
async def list_revisions(
    dataset_id: str, request: Request, access: SummaryAccess
) -> JSONResponse:
    parsed_id = _uuid(dataset_id)
    scope = f"dataset-revisions:{access.project_id}:{parsed_id}"
    limit, after = list_position(request, scope)
    async with read_transaction(get_context(request)) as db:
        result = await datasets.list_revisions(
            db, access.project_id, parsed_id, after, limit
        )
    if result is None:
        raise not_found()
    rows, last = result
    return JSONResponse(
        {
            "dataset_id": str(parsed_id),
            "revisions": rows,
            "next_cursor": next_cursor(request, scope, last),
        }
    )


@router.post("/{dataset_id}/revisions")
async def create_revision(
    dataset_id: str, request: Request, access: WriteAccess
) -> JSONResponse:
    parsed_id = _uuid(dataset_id)
    payload = await _body(request, RevisionRequest)
    if any(isinstance(case, CaptureCase) for case in payload.cases):
        await content_access(request, access.auth)
    try:
        async with _write_transaction(request, access) as db:
            revision_id = await datasets.create_revision(
                db, access.project_id, parsed_id, payload
            )
    except datasets.RevisionConflict:
        raise ApiError(409, "revision_conflict") from None
    except datasets.SourceUnavailable:
        raise not_found() from None
    except ValueError:
        raise ApiError(400, "malformed_json") from None
    if revision_id is None:
        raise not_found()
    return JSONResponse(
        {
            "dataset_id": str(parsed_id),
            "revision_id": str(revision_id),
            "version": payload.version,
        },
        status_code=201,
    )


@router.get("/{dataset_id}/revisions/{revision_id}")
async def get_revision(
    dataset_id: str, revision_id: str, request: Request, access: SummaryAccess
) -> JSONResponse:
    parsed_dataset, parsed_revision = _uuid(dataset_id), _uuid(revision_id)
    may_read_content = False
    if _allows(Action.READ_CONTENT, access, condition=True):
        try:
            await content_access(request, access.auth)
        except ApiError as error:
            if error.status != 404:
                raise
        else:
            may_read_content = True
    async with read_transaction(get_context(request)) as db:
        result = await datasets.read_revision(
            db,
            access.project_id,
            parsed_dataset,
            parsed_revision,
            may_read_content=may_read_content,
        )
    if result is None:
        raise not_found()
    return JSONResponse(result)
