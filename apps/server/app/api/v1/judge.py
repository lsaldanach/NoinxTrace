"""Opt-in model judge for one case of a completed regression run.

A judgement is advisory. It is stored beside the run and never changes the
run's verdict, counts or baseline eligibility. Each request makes at most one
provider call, through the replay gateway, budget and job states.
"""

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Annotated
from uuid import UUID, uuid5

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app import datasets
from app.api.http import ApiError, read_json_bytes
from app.api.v1.deps import ProjectAccess, get_context
from app.api.v1.paid import cents, price_active, session_live
from app.api.v1.read_access import not_found, read_transaction, summary_access
from app.core.authorization import Action, Credential, is_allowed
from app.db.admission import EVAL_SUBMIT_SLOTS, AdmissionBusy, held_slot
from app.db.models import (
    DatasetCaptureContent,
    DatasetRevision,
    EvalJudgement,
    EvalRun,
    EvalSummary,
    Job,
    Price,
    Project,
    ProjectJobBudget,
)
from app.evaluation.compare import candidate_digest, canonical
from app.evaluation.validation import IDEMPOTENCY_KEY, Candidate, check_content
from app.evaluators import judge
from app.ingest.decode import check_representation, decode
from app.ingest.errors import IngestError
from app.ingest.search_text import lock_search_project
from app.jobs.service import (
    BudgetExceeded,
    IdempotencyConflict,
    JobForbidden,
    JobIntent,
    JobService,
    Lease,
)
from app.lifecycle_scope import revision_is_clean, revision_sources_unexpired
from app.pricing import estimate
from app.provider_gateway import TIMEOUT_SECONDS, Gateway, GatewayError, Route
from app.read.cursors import utc_text
from app.read.search import search_enabled

router = APIRouter(prefix="/v1/eval-runs")
PROVIDER = "openai"
INPUT_FRAMING_TOKENS = 256
MAX_CEILING_CENTS = 100
MAX_JUDGEMENTS_PER_RUN = 100
MAX_REQUEST_BYTES = 262_144
LEASE_SECONDS = 60
_UNRESOLVED = ("dispatching", "uncertain")

SummaryAccess = Annotated[ProjectAccess, Depends(summary_access)]


class JudgementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    position: Annotated[int, Field(ge=1, le=50)]
    rubric_version: int
    # The same candidate object the run scored. Only its digest is kept by runs.
    candidate: Candidate = Field(repr=False)


@dataclass(frozen=True, slots=True)
class Plan:
    route: Route
    data: str = field(repr=False)
    instructions: str = field(repr=False)
    captured: bool
    revision_id: UUID
    input_bound: int
    price: Price
    priced_at: object
    ceiling: int
    fingerprint: bytes
    run_identity: tuple[bytes, UUID, datetime]


def _identity(run: EvalRun) -> tuple[bytes, UUID, datetime]:
    """Tell a run apart from a later one that reuses its ID."""
    return run.candidate_digest, run.revision_id, run.created_at


async def judge_access(access: SummaryAccess) -> ProjectAccess:
    # The published matrix row covers both replay and the paid judge.
    if not is_allowed(
        Action.REQUEST_REPLAY, Credential.SESSION, access.role, condition_met=True
    ):
        raise not_found()
    return access


JudgeAccess = Annotated[ProjectAccess, Depends(judge_access)]


def _conflict() -> ApiError:
    return ApiError(409, "forbidden")


def _case_key(run_id: UUID, position: int) -> UUID:
    return uuid5(run_id, f"judge:{position}")


def _query(request: Request) -> None:
    if len(request.query_params.multi_items()) != 1 or request.query_params.keys() != {
        "project_id"
    }:
        raise ApiError(400, "malformed_json")


def _run_id(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError:
        raise not_found() from None
    if value != str(parsed):
        raise not_found()
    return parsed


async def _body(request: Request) -> JudgementRequest:
    try:
        check_representation(
            request.headers.getlist("content-type"),
            request.headers.getlist("content-encoding"),
        )
        data = await read_json_bytes(request, max_bytes=MAX_REQUEST_BYTES)
        return await run_in_threadpool(
            lambda: JudgementRequest.model_validate(decode(data))
        )
    except IngestError as error:
        code = "malformed_json" if error.code == "invalid_batch" else error.code
        raise ApiError(
            400 if error.code == "invalid_batch" else error.status, code
        ) from None
    except ValidationError:
        raise ApiError(400, "malformed_json") from None


async def _policy(db: AsyncSession, request: Request, access: ProjectAccess) -> str:
    """Return the project's approved judge model while the caller may use it."""
    role = await get_context(request).sessions.role_in_project(
        db, access.auth.principal.principal_id, access.project_id
    )
    model = await db.scalar(
        sa.select(Project.judge_model).where(
            Project.id == access.project_id, session_live(request, access)
        )
    )
    if not is_allowed(
        Action.REQUEST_REPLAY,
        Credential.SESSION,
        role,
        condition_met=model is not None,
    ):
        raise not_found()
    return model


async def _visible_run(
    db: AsyncSession, project_id: UUID, run_id: UUID
) -> EvalRun | None:
    """The run, unless it is deleted, being deleted or waiting for expiry."""
    return await db.scalar(
        sa.select(EvalRun)
        .join(
            Job,
            sa.and_(
                Job.project_id == EvalRun.project_id,
                Job.operation == "evaluation",
                Job.grant_id == EvalRun.id,
            ),
        )
        .where(
            EvalRun.project_id == project_id,
            EvalRun.id == run_id,
            revision_is_clean(EvalRun.project_id, EvalRun.revision_id),
            revision_sources_unexpired(EvalRun.project_id, EvalRun.revision_id),
        )
        .limit(1)
    )


async def _require_run(request: Request, project_id: UUID, run_id: UUID) -> None:
    async with read_transaction(get_context(request)) as db:
        if await _visible_run(db, project_id, run_id) is None:
            raise not_found()


async def _plan(
    db: AsyncSession,
    request: Request,
    access: ProjectAccess,
    run_id: UUID,
    body: JudgementRequest,
) -> Plan:
    """Apply current permissions and policy, then build the exact request."""
    gateway: Gateway = request.app.state.replay_gateway
    route = gateway.route(PROVIDER, await _policy(db, request, access))
    instructions = judge.RUBRICS.get(body.rubric_version)
    if route is None:
        raise not_found()
    if instructions is None:
        raise ApiError(400, "malformed_json")
    project_id = access.project_id
    run = await _visible_run(db, project_id, run_id)
    if run is None or not await db.scalar(
        sa.select(EvalSummary.run_id).where(
            EvalSummary.project_id == project_id, EvalSummary.run_id == run_id
        )
    ):
        raise not_found()
    outputs = {item.position: item.output for item in body.candidate.outputs}
    if (
        body.candidate.label != run.label
        or candidate_digest(outputs) != run.candidate_digest
    ):
        raise _conflict()
    if body.position not in outputs or body.position > run.case_count:
        raise _conflict()
    dataset_id = await db.scalar(
        sa.select(DatasetRevision.dataset_id).where(
            DatasetRevision.project_id == project_id,
            DatasetRevision.id == run.revision_id,
        )
    )
    revision = await datasets.read_revision(
        db,
        project_id,
        dataset_id,
        run.revision_id,
        may_read_content=await search_enabled(db, project_id),
    )
    if revision is None:
        raise not_found()
    case = revision["cases"][body.position - 1]
    # A capture case has no values once purged or while search is off.
    if "input" not in case:
        raise not_found()
    values = (case["input"], case["expected_output"], outputs[body.position])
    try:
        for value in values:
            check_content(value)
    except ValueError:
        raise _conflict() from None
    data = judge.judge_data(*values)
    size = len(data.encode("utf-8"))
    if size > judge.MAX_DATA_BYTES:
        raise ApiError(413, "payload_too_large")
    if gateway.contains_credential(data):
        raise _conflict()
    now = await db.scalar(sa.select(sa.func.clock_timestamp()))
    price = await db.scalar(
        sa.select(Price)
        .where(
            Price.provider == route.provider,
            Price.model == route.model,
            Price.effective_from <= now,
        )
        .order_by(Price.effective_from.desc())
        .limit(1)
    )
    # A byte per token plus framing bounds the text-only request.
    input_bound = size + len(instructions.encode("utf-8")) + INPUT_FRAMING_TOKENS
    _, _, amount = estimate(input_bound, judge.MAX_OUTPUT_TOKENS, now, price)
    # Unknown prices and currencies fail closed.
    if (
        price is None
        or amount is None
        or price.currency != "USD"
        or amount > Decimal(MAX_CEILING_CENTS).scaleb(-2)
    ):
        raise _conflict()
    ceiling = cents(amount)
    fingerprint = sha256(
        canonical(
            [
                data,
                body.rubric_version,
                judge.JUDGE_VERSION,
                route.model,
                route.destination,
                str(price.id),
                ceiling,
            ]
        )
    ).digest()
    return Plan(
        route,
        data,
        instructions,
        case["provenance"] == "capture",
        run.revision_id,
        input_bound,
        price,
        now,
        ceiling,
        fingerprint,
        _identity(run),
    )


def _guard(
    request: Request, access: ProjectAccess, position: int, plan: Plan
) -> sa.ColumnElement[bool]:
    """Recheck policy in the statement that commits the intent to send."""
    enabled = [
        Project.id == access.project_id,
        Project.judge_model == plan.route.model,
    ]
    conditions = [
        price_active(plan.route, plan.price),
        session_live(request, access),
    ]
    if plan.captured:
        enabled.append(Project.search_text_enabled)
        conditions.append(
            sa.select(DatasetCaptureContent.position)
            .where(
                DatasetCaptureContent.project_id == access.project_id,
                DatasetCaptureContent.revision_id == plan.revision_id,
                DatasetCaptureContent.position == position,
            )
            .exists()
        )
    return sa.and_(sa.select(Project.id).where(*enabled).exists(), *conditions)


async def _judgements(
    db: AsyncSession, project_id: UUID, run_id: UUID, *, job_id: UUID | None = None
) -> list[dict]:
    query = (
        sa.select(
            Job,
            EvalJudgement,
            (Job.lease_until <= sa.func.clock_timestamp()).label("expired"),
        )
        .outerjoin(
            EvalJudgement,
            sa.and_(
                EvalJudgement.project_id == Job.project_id,
                EvalJudgement.job_id == Job.id,
            ),
        )
        .where(
            Job.project_id == project_id,
            Job.operation == "judge",
            Job.source_id == run_id,
        )
        .order_by(Job.created_at, Job.id)
        .limit(MAX_JUDGEMENTS_PER_RUN)
    )
    if job_id is not None:
        query = query.where(Job.id == job_id)
    positions = {_case_key(run_id, position): position for position in range(1, 51)}
    return [
        {
            "judgement_id": str(job.id),
            "eval_run_id": str(run_id),
            "position": positions.get(job.grant_id),
            "state": "uncertain"
            if job.state == "dispatching" and expired
            else job.state,
            "advisory": True,
            "currency": job.currency,
            "ceiling_minor_units": job.ceiling_units,
            "actual_minor_units": job.actual_units,
            "result": None
            if row is None
            else {
                "verdict": row.verdict,
                "score": row.score,
                "uncertainty": row.uncertainty,
                "rubric_version": row.rubric_version,
                "judge_version": row.judge_version,
                "provider": row.provider,
                "model": row.model,
                "input_tokens": row.input_tokens,
                "output_tokens": row.output_tokens,
                "created_at": utc_text(row.created_at),
            },
        }
        for job, row, expired in await db.execute(query)
    ]


async def _handle(
    request: Request, project_id: UUID, run_id: UUID, job_id: UUID
) -> JSONResponse:
    # No policy recheck: after a committed send the caller must learn its handle.
    async with read_transaction(get_context(request)) as db:
        [handle] = await _judgements(db, project_id, run_id, job_id=job_id)
    return JSONResponse(handle, status_code=202)


@router.get("/{run_id}/judgements")
async def list_judgements(
    run_id: str, request: Request, access: SummaryAccess
) -> JSONResponse:
    _query(request)
    parsed = _run_id(run_id)
    async with read_transaction(get_context(request)) as db:
        if await _visible_run(db, access.project_id, parsed) is None:
            raise not_found()
        items = await _judgements(db, access.project_id, parsed)
    return JSONResponse({"judgements": items})


@router.post("/{run_id}/judgements")
async def create_judgement(
    run_id: str, request: Request, access: JudgeAccess
) -> JSONResponse:
    _query(request)
    parsed = _run_id(run_id)
    keys = request.headers.getlist("idempotency-key")
    if len(keys) != 1 or not IDEMPOTENCY_KEY.fullmatch(keys[0]):
        raise ApiError(400, "malformed_json")
    context = get_context(request)
    actor = access.auth.principal.principal_id
    try:
        # Shares the slots that bound buffered evaluation bodies. They are
        # released before the provider call.
        async with held_slot(
            request.app.state.admission_sessions,
            (f"eval-submit:{access.project_id}:{actor}", 2),
            ("eval-submit", EVAL_SUBMIT_SLOTS),
        ):
            try:
                body = await asyncio.wait_for(
                    _body(request),
                    timeout=context.settings.ingest_limits.body_timeout_seconds,
                )
            except TimeoutError:
                raise ApiError(
                    503, "temporarily_unavailable", headers={"Retry-After": "5"}
                ) from None
        return await _judge(request, access, parsed, keys[0], body)
    except JobForbidden:
        raise not_found() from None
    except (IdempotencyConflict, BudgetExceeded):
        raise _conflict() from None
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != "57014":
            raise
        raise ApiError(503, "temporarily_unavailable") from None
    except AdmissionBusy:
        raise ApiError(429, "rate_limited", headers={"Retry-After": "1"}) from None
    except PoolTimeoutError:
        raise ApiError(
            503, "temporarily_unavailable", headers={"Retry-After": "5"}
        ) from None


async def _judge(
    request: Request,
    access: ProjectAccess,
    run_id: UUID,
    key: str,
    body: JudgementRequest,
) -> JSONResponse:
    context = get_context(request)
    project_id = access.project_id
    actor = access.auth.principal.principal_id
    outputs = {item.position: item.output for item in body.candidate.outputs}
    request_digest = sha256(
        canonical(
            [
                "judge-v1",
                str(project_id),
                str(run_id),
                body.position,
                body.rubric_version,
                body.candidate.label,
                candidate_digest(outputs).hex(),
            ]
        )
    ).digest()
    # A repeat reads its handle whatever changed since, and never sends again.
    async with read_transaction(context) as db:
        existing = (
            await db.execute(
                sa.select(Job.id, Job.source_id, Job.request_digest).where(
                    Job.project_id == project_id,
                    Job.actor_id == actor,
                    Job.operation == "judge",
                    Job.idempotency_digest == sha256(key.encode("ascii")).digest(),
                )
            )
        ).one_or_none()
    if existing is not None:
        if existing.request_digest != request_digest:
            raise _conflict()
        await _require_run(request, project_id, existing.source_id)
        return await _handle(request, project_id, existing.source_id, existing.id)
    async with read_transaction(context) as db:
        first = await _plan(db, request, access, run_id, body)
        budget = await db.get(ProjectJobBudget, project_id)
        if budget is None or budget.currency != first.price.currency:
            raise _conflict()
    case_key = _case_key(run_id, body.position)
    intent = JobIntent(
        project_id,
        actor,
        "judge",
        run_id,
        case_key,
        request_digest,
        first.price.currency,
        first.ceiling,
    )
    plan: Plan | None = None

    async def authorize(db: AsyncSession, _: JobIntent) -> bool:
        nonlocal plan
        await lock_search_project(db, project_id, shared=True)
        plan = await _plan(db, request, access, run_id, body)
        if plan.fingerprint != first.fingerprint:
            raise _conflict()
        # Submissions serialize on the budget row, so this count cannot race.
        total, unresolved = (
            await db.execute(
                sa.select(
                    sa.func.count(),
                    sa.func.count().filter(
                        Job.grant_id == case_key, Job.state.in_(_UNRESOLVED)
                    ),
                ).where(
                    Job.project_id == project_id,
                    Job.operation == "judge",
                    Job.source_id == run_id,
                )
            )
        ).one()
        # An unresolved send may already be billed. A new key must not repeat it.
        if unresolved or total >= MAX_JUDGEMENTS_PER_RUN:
            raise _conflict()
        return True

    def dispatch_guard() -> sa.ColumnElement[bool]:
        assert plan is not None
        return _guard(request, access, body.position, plan)

    jobs = JobService(
        context.session_factory,
        authorize=authorize,
        lease_duration=timedelta(seconds=LEASE_SECONDS),
    )
    send_deadline = asyncio.get_running_loop().time() + LEASE_SECONDS
    job_id, lease = await jobs.dispatch_once(intent, key, dispatch_guard=dispatch_guard)
    if lease is not None:
        assert plan is not None
        await _dispatch(
            jobs, lease, request, run_id, body, plan, send_deadline=send_deadline
        )
    else:
        await _require_run(request, project_id, run_id)
    return await _handle(request, project_id, run_id, job_id)


async def _dispatch(
    jobs: JobService,
    lease: Lease,
    request: Request,
    run_id: UUID,
    body: JudgementRequest,
    plan: Plan,
    *,
    send_deadline: float,
) -> None:
    try:
        await _send_and_settle(
            jobs,
            lease,
            request.app.state.replay_gateway,
            run_id,
            body,
            plan,
            send_deadline,
        )
    except (GatewayError, TimeoutError):
        await jobs.mark_uncertain(lease)
    except Exception:  # noqa: BLE001 - any failure leaves the outcome unknown
        with contextlib.suppress(Exception):
            await jobs.mark_uncertain(lease)
        raise ApiError(503, "temporarily_unavailable") from None


async def _send_and_settle(
    jobs: JobService,
    lease: Lease,
    gateway: Gateway,
    run_id: UUID,
    body: JudgementRequest,
    plan: Plan,
    send_deadline: float,
) -> None:
    now = asyncio.get_running_loop().time()
    if now >= send_deadline:
        raise TimeoutError
    deadline = min(send_deadline, now + TIMEOUT_SECONDS)
    async with asyncio.timeout_at(deadline):
        completion = await gateway.complete(
            plan.route,
            plan.data,
            judge.MAX_OUTPUT_TOKENS,
            deadline=deadline,
            instructions=plan.instructions,
        )
    if not (
        0 <= completion.input_tokens <= plan.input_bound
        and 0 <= completion.output_tokens <= judge.MAX_OUTPUT_TOKENS
    ):
        raise GatewayError("usage exceeds authorized bounds")
    _, _, amount = estimate(
        completion.input_tokens, completion.output_tokens, plan.priced_at, plan.price
    )
    assert amount is not None
    verdict = judge.parse_verdict(completion.text)
    if verdict is None:
        # The provider answered and billed, so settle the cost without a result.
        await jobs.complete(lease, actual_units=cents(amount), succeeded=False)
        return

    async def save_result(db: AsyncSession) -> None:
        # The run may have been deleted, hidden or recreated under the same ID
        # during the call. The call was billed, so settle its cost and keep no
        # verdict, as replay does. The project lock of this transaction orders
        # the check against retention.
        run = await _visible_run(db, lease.project_id, run_id)
        if run is None or _identity(run) != plan.run_identity:
            return
        await db.execute(
            sa.insert(EvalJudgement.__table__).values(
                project_id=lease.project_id,
                job_id=lease.job_id,
                run_id=run_id,
                position=body.position,
                rubric_version=body.rubric_version,
                judge_version=judge.JUDGE_VERSION,
                provider=plan.route.provider,
                model=plan.route.model,
                price_id=plan.price.id,
                input_tokens=completion.input_tokens,
                output_tokens=completion.output_tokens,
                verdict=verdict.verdict,
                score=verdict.score,
                uncertainty=verdict.uncertainty,
            )
        )

    await jobs.complete(
        lease,
        actual_units=cents(amount),
        result_id=lease.job_id,
        save_result=save_result,
    )
