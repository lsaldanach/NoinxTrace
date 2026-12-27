"""Dashboard endpoints for offline regression runs."""

import asyncio
import re
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from app.api.http import ApiError, read_json_bytes
from app.api.v1.deps import ProjectAccess, get_context
from app.api.v1.listing import list_position, next_cursor
from app.api.v1.read_access import not_found, read_transaction, summary_access
from app.core.authorization import Action, Credential, Role, is_allowed
from app.dataset_validation import MAX_BODY_BYTES, MAX_CASES
from app.db.admission import EVAL_SUBMIT_SLOTS, AdmissionBusy, held_slot
from app.db.models import ProjectJobBudget
from app.evaluation import runs
from app.evaluation.runner import EvalRunner
from app.evaluation.validation import IDEMPOTENCY_KEY, RunRequest
from app.ingest.decode import check_representation, decode
from app.ingest.errors import IngestError
from app.jobs.service import (
    BudgetExceeded,
    IdempotencyConflict,
    JobForbidden,
    JobService,
)

router = APIRouter(prefix="/v1/eval-runs")
SummaryAccess = Annotated[ProjectAccess, Depends(summary_access)]
_INTEGER = re.compile(r"[0-9]{1,3}")


def _conflict() -> ApiError:
    return ApiError(409, "forbidden")


async def eval_write_access(access: SummaryAccess) -> ProjectAccess:
    if not is_allowed(Action.RUN_EVALUATION, Credential.SESSION, access.role):
        raise not_found()
    return access


WriteAccess = Annotated[ProjectAccess, Depends(eval_write_access)]


def _run_id(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError:
        raise not_found() from None
    if value != str(parsed):
        raise not_found()
    return parsed


def _params(request: Request, allowed: set[str]) -> dict[str, str]:
    items = request.query_params.multi_items()
    keys = [key for key, _ in items]
    if len(set(keys)) != len(keys) or not {"project_id"} <= set(keys) <= allowed:
        raise ApiError(400, "malformed_json")
    return dict(items)


def _unavailable(error: DBAPIError) -> ApiError | None:
    if getattr(error.orig, "sqlstate", None) == "57014":
        return ApiError(503, "temporarily_unavailable", headers={"Retry-After": "5"})
    return None


async def _body(request: Request) -> RunRequest:
    try:
        check_representation(
            request.headers.getlist("content-type"),
            request.headers.getlist("content-encoding"),
        )
        data = await read_json_bytes(request, max_bytes=MAX_BODY_BYTES)
        return await run_in_threadpool(lambda: RunRequest.model_validate(decode(data)))
    except IngestError as error:
        code = "malformed_json" if error.code == "invalid_batch" else error.code
        raise ApiError(
            400 if error.code == "invalid_batch" else error.status, code
        ) from None
    except ValidationError:
        raise ApiError(400, "malformed_json") from None


async def _status(
    request: Request, project_id: UUID, run_id: UUID, *, after: int = 0, limit: int
) -> dict:
    async with read_transaction(get_context(request)) as db:
        payload = await runs.read_run(db, project_id, run_id, after=after, limit=limit)
    if payload is None:
        raise not_found()
    return payload


@router.post("")
async def create_run(request: Request, access: WriteAccess) -> JSONResponse:
    _params(request, {"project_id"})
    keys = request.headers.getlist("idempotency-key")
    if len(keys) != 1 or not IDEMPOTENCY_KEY.fullmatch(keys[0]):
        raise ApiError(400, "malformed_json")
    key = keys[0]
    context = get_context(request)
    actor = access.auth.principal.principal_id
    runner: EvalRunner | None = request.app.state.eval_runner
    try:
        # The slot bounds buffered bodies, so it is taken before reading one. The
        # read deadline keeps a slow upload from holding its connection.
        async with held_slot(
            request.app.state.admission_sessions,
            (f"eval-submit:{access.project_id}:{actor}", 2),
            ("eval-submit", EVAL_SUBMIT_SLOTS),
        ):
            try:
                payload = await asyncio.wait_for(
                    _body(request),
                    timeout=context.settings.ingest_limits.body_timeout_seconds,
                )
            except asyncio.TimeoutError:  # noqa: UP041 - distinct on Python 3.10
                raise ApiError(
                    503, "temporarily_unavailable", headers={"Retry-After": "5"}
                ) from None
            async with read_transaction(context) as db:
                currency = await db.scalar(
                    sa.select(ProjectJobBudget.currency).where(
                        ProjectJobBudget.project_id == access.project_id
                    )
                )
            if currency is None:
                raise _conflict()
            try:
                prepared = runs.prepare(
                    access.project_id, actor, key, payload, currency
                )
            except runs.InvalidRun:
                raise ApiError(400, "malformed_json") from None
            jobs = JobService(
                context.session_factory,
                authorize=runs.submission_authorizer(prepared),
            )
            try:
                await jobs.enqueue(prepared.intent, key)
            except JobForbidden:
                raise not_found() from None
            except runs.InvalidRun:
                raise ApiError(400, "malformed_json") from None
            except (IdempotencyConflict, BudgetExceeded, runs.BaselineUnavailable):
                raise _conflict() from None
            except runs.RunQuotaExceeded:
                if runner is not None:
                    runner.wake(access.project_id)
                raise ApiError(
                    429, "rate_limited", headers={"Retry-After": "5"}
                ) from None
            except DBAPIError as error:
                raise _unavailable(error) or error  # noqa: B904
    except AdmissionBusy:
        if runner is not None:
            runner.wake(access.project_id)
        raise ApiError(429, "rate_limited", headers={"Retry-After": "1"}) from None
    if runner is not None:
        runner.wake(access.project_id)
    return JSONResponse(
        await _status(request, access.project_id, prepared.run_id, limit=MAX_CASES),
        status_code=202,
    )


@router.get("")
async def list_runs(request: Request, access: SummaryAccess) -> JSONResponse:
    scope = f"eval-runs:{access.project_id}"
    limit, after = list_position(request, scope)
    async with read_transaction(get_context(request)) as db:
        rows, last = await runs.list_runs(db, access.project_id, after, limit)
    return JSONResponse(
        {"runs": rows, "next_cursor": next_cursor(request, scope, last)}
    )


@router.get("/{run_id}")
async def get_run(run_id: str, request: Request, access: SummaryAccess) -> JSONResponse:
    values = _params(request, {"project_id", "after", "limit"})
    after, limit = values.get("after", "0"), values.get("limit", str(MAX_CASES))
    if not (_INTEGER.fullmatch(after) and _INTEGER.fullmatch(limit)):
        raise ApiError(400, "malformed_json")
    if not 0 <= int(after) < MAX_CASES or not 1 <= int(limit) <= MAX_CASES:
        raise ApiError(400, "malformed_json")
    return JSONResponse(
        await _status(
            request,
            access.project_id,
            _run_id(run_id),
            after=int(after),
            limit=int(limit),
        )
    )


@router.post("/{run_id}/cancel")
async def cancel_run(
    run_id: str, request: Request, access: WriteAccess
) -> JSONResponse:
    """Cancel a run no worker has claimed. Its creator or an admin may do so."""
    _params(request, {"project_id"})
    parsed = _run_id(run_id)
    context = get_context(request)
    async with read_transaction(context) as db:
        job = await runs.find_job(db, access.project_id, parsed)
    if job is None or (
        access.role is not Role.ADMIN
        and job.actor_id != access.auth.principal.principal_id
    ):
        raise not_found()
    jobs = JobService(context.session_factory, authorize=runs.worker_authorize)
    try:
        cancelled = await jobs.cancel_queued(
            access.project_id, job.id, operation="evaluation"
        )
    except DBAPIError as error:
        raise _unavailable(error) or error  # noqa: B904
    if not cancelled:
        raise _conflict()
    return JSONResponse(
        await _status(request, access.project_id, parsed, limit=MAX_CASES)
    )
