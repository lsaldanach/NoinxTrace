"""Preview, authorize and dispatch one edited, text-only model span."""

import asyncio
import contextlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from hashlib import sha256
from typing import Annotated
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.http import ApiError, read_json_bytes
from app.api.v1.deps import ProjectAccess, get_context
from app.api.v1.read_access import not_found, read_transaction, summary_access
from app.core.authorization import Action, Credential, is_allowed
from app.core.ingest_keys import Peppers
from app.core.sessions import session_digest
from app.db.admission import PREVIEW_SLOTS, AdmissionBusy, held_slot
from app.db.models import (
    BrowserSession,
    Job,
    Price,
    Principal,
    Project,
    ProjectJobBudget,
    ReplayResult,
    Span,
    SpanSearchText,
)
from app.ingest.decode import check_representation, decode
from app.ingest.errors import IngestError
from app.ingest.search_text import lock_search_project, redact_projected_text
from app.jobs.service import (
    BudgetExceeded,
    IdempotencyConflict,
    JobForbidden,
    JobIntent,
    JobService,
    Lease,
)
from app.lifecycle_scope import trace_is_live
from app.pricing import estimate
from app.provider_gateway import MODEL_ID, TIMEOUT_SECONDS, Gateway, GatewayError, Route
from app.read.cursors import utc_text

router = APIRouter(prefix="/v1/replay")
MAX_PROMPT_BYTES = 4096
MAX_OUTPUT_BYTES = 16_384
MAX_OUTPUT_TOKENS = 512
INPUT_FRAMING_TOKENS = 256
MAX_CEILING_CENTS = 100
PREVIEW_SECONDS = 300
LEASE_SECONDS = 60
_TOKEN = re.compile(
    r"([0-9a-f]{32})\.([0-9]{1,12})\.([0-9]{1,3})\.([0-9a-f]{64})\.([0-9a-f]{64})"
)


class ReplayEdits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trace_id: UUID
    span_id: UUID
    provider: Annotated[str, Field(pattern=rf"^{MODEL_ID}$", max_length=64)]
    model: Annotated[str, Field(pattern=rf"^{MODEL_ID}$", max_length=128)]
    prompt: Annotated[str, Field(min_length=1, max_length=MAX_PROMPT_BYTES, repr=False)]


class Confirmation(ReplayEdits):
    preview_token: Annotated[str, Field(max_length=180, repr=False)]


@dataclass(frozen=True, slots=True)
class Plan:
    route: Route
    before: str = field(repr=False)
    prompt: str = field(repr=False)
    input_bound: int
    source_created_at: datetime
    price: Price
    priced_at: datetime
    amount: Decimal
    ceiling: int
    fingerprint: str


def _digest(value: object) -> bytes:
    return sha256(
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    ).digest()


def _signature(
    peppers: Peppers, access: ProjectAccess, edits: ReplayEdits, grant: str
) -> str:
    key = peppers.digest(peppers.current_version, "replay-preview-v1", "")
    assert key is not None
    binding = _digest(
        [
            str(access.auth.principal.principal_id),
            str(access.project_id),
            edits.model_dump(mode="json", exclude={"preview_token"}),
            grant,
        ]
    )
    return hmac.digest(key, binding, "sha256").hex()


def _conflict() -> ApiError:
    return ApiError(409, "forbidden")


def _query(request: Request) -> None:
    if len(request.query_params.multi_items()) != 1 or request.query_params.keys() != {
        "project_id"
    }:
        raise ApiError(400, "malformed_json")


async def _body[Model: ReplayEdits](request: Request, model: type[Model]) -> Model:
    _query(request)
    try:
        async with asyncio.timeout(5):
            check_representation(
                request.headers.getlist("content-type"),
                request.headers.getlist("content-encoding"),
            )
            raw = await read_json_bytes(request, max_bytes=27_000)
        return model.model_validate(decode(raw))
    except TimeoutError:
        raise ApiError(503, "temporarily_unavailable") from None
    except IngestError as error:
        if error.code == "invalid_batch":
            raise ApiError(400, "malformed_json") from None
        raise ApiError(error.status, error.code) from None
    except ValidationError:
        raise ApiError(400, "malformed_json") from None


async def replay_access(
    access: Annotated[ProjectAccess, Depends(summary_access)],
) -> ProjectAccess:
    if not is_allowed(
        Action.REQUEST_REPLAY, Credential.SESSION, access.role, condition_met=True
    ):
        raise not_found()
    return access


ReplayAccess = Annotated[ProjectAccess, Depends(replay_access)]


def _session_live(request: Request, access: ProjectAccess) -> sa.ColumnElement[bool]:
    idle = timedelta(seconds=get_context(request).settings.session_idle_seconds)
    now = sa.func.statement_timestamp()
    return (
        sa.select(BrowserSession.token_digest)
        .join(Principal, Principal.id == BrowserSession.principal_id)
        .where(
            BrowserSession.token_digest == session_digest(access.auth.token),
            BrowserSession.principal_id == access.auth.principal.principal_id,
            BrowserSession.revoked_at.is_(None),
            BrowserSession.expires_at > now,
            BrowserSession.last_seen_at > now - idle,
            Principal.disabled_at.is_(None),
        )
        .exists()
    )


async def _policy(db: AsyncSession, request: Request, access: ProjectAccess) -> None:
    context = get_context(request)
    role = await context.sessions.role_in_project(
        db, access.auth.principal.principal_id, access.project_id
    )
    enabled = await db.scalar(
        sa.select(
            sa.and_(
                Project.replay_enabled,
                Project.search_text_enabled,
                _session_live(request, access),
            )
        ).where(Project.id == access.project_id)
    )
    if not is_allowed(
        Action.REQUEST_REPLAY, Credential.SESSION, role, condition_met=enabled is True
    ):
        raise not_found()


def _clean(gateway: Gateway, value: str, limit: int) -> str | None:
    try:
        # A lone surrogate cannot be encoded; treat it as invalid input.
        if len(value.encode("utf-8")) > limit or gateway.contains_credential(value):
            return None
    except UnicodeEncodeError:
        return None
    clean = redact_projected_text(value)
    return clean if clean and not gateway.contains_credential(clean) else None


def _source(project_id: UUID, edits: ReplayEdits):
    return (
        sa.select(SpanSearchText.body, Span.capture_policy_version, Span.created_at)
        .join(
            Span,
            sa.and_(
                Span.project_id == SpanSearchText.project_id,
                Span.span_id == SpanSearchText.span_id,
                Span.trace_id == SpanSearchText.trace_id,
            ),
        )
        .where(
            Span.project_id == project_id,
            Span.trace_id == edits.trace_id,
            Span.span_id == edits.span_id,
            Span.kind == "model",
            SpanSearchText.field == "input",
            trace_is_live(Span.project_id, Span.trace_id),
        )
    )


async def _plan(
    db: AsyncSession, gateway: Gateway, project_id: UUID, edits: ReplayEdits
) -> Plan:
    route = gateway.route(edits.provider, edits.model)
    if route is None:
        raise not_found()
    prompt = _clean(gateway, edits.prompt, MAX_PROMPT_BYTES)
    if prompt is None:
        raise ApiError(400, "malformed_json")
    row = (await db.execute(_source(project_id, edits))).one_or_none()
    if row is None or (before := _clean(gateway, row.body, MAX_PROMPT_BYTES)) is None:
        raise not_found()
    now = await db.scalar(sa.select(sa.func.clock_timestamp()))
    rate = await db.scalar(
        sa.select(Price)
        .where(
            Price.provider == route.provider,
            Price.model == route.model,
            Price.effective_from <= now,
        )
        .order_by(Price.effective_from.desc())
        .limit(1)
    )
    # A byte per token plus framing is a conservative bound for the text-only
    # OpenAI route. Unknown prices and currencies fail closed.
    input_bound = len(prompt.encode("utf-8")) + INPUT_FRAMING_TOKENS
    _, _, amount = estimate(input_bound, MAX_OUTPUT_TOKENS, now, rate)
    if (
        rate is None
        or amount is None
        or rate.currency != "USD"
        or amount > Decimal(MAX_CEILING_CENTS).scaleb(-2)
    ):
        raise _conflict()
    ceiling = _cents(amount)
    fingerprint = _digest(
        [
            before,
            prompt,
            row.capture_policy_version,
            utc_text(row.created_at),
            route.provider,
            route.model,
            route.destination,
            str(rate.id),
            rate.version,
            rate.currency,
            str(rate.input_per_million),
            str(rate.output_per_million),
            utc_text(rate.effective_from),
            utc_text(rate.effective_until) if rate.effective_until else None,
            input_bound,
            MAX_OUTPUT_TOKENS,
            str(amount),
            ceiling,
        ]
    ).hex()
    return Plan(
        route,
        before,
        prompt,
        input_bound,
        row.created_at,
        rate,
        now,
        amount,
        ceiling,
        fingerprint,
    )


def _cents(amount: Decimal) -> int:
    return int(amount.scaleb(2).to_integral_value(rounding=ROUND_CEILING))


@router.post("/preview")
async def preview(request: Request, access: ReplayAccess) -> JSONResponse:
    operator = access.auth.principal.principal_id
    try:
        # Taken before the body, which _body reads under a 5 second deadline.
        async with held_slot(
            request.app.state.admission_sessions,
            (f"replay-preview:{access.project_id}:{operator}", 2),
            ("replay-preview", PREVIEW_SLOTS),
        ):
            return await _preview(request, access)
    except AdmissionBusy:
        raise ApiError(429, "rate_limited", headers={"Retry-After": "1"}) from None
    except PoolTimeoutError:
        raise ApiError(
            503, "temporarily_unavailable", headers={"Retry-After": "5"}
        ) from None


async def _preview(request: Request, access: ProjectAccess) -> JSONResponse:
    edits = await _body(request, ReplayEdits)
    context = get_context(request)
    async with read_transaction(context) as db:
        await _policy(db, request, access)
        plan = await _plan(
            db, request.app.state.replay_gateway, access.project_id, edits
        )
        budget = await db.get(ProjectJobBudget, access.project_id)
        if (
            budget is None
            or budget.currency != plan.price.currency
            or budget.limit_units - budget.held_units - budget.spent_units
            < plan.ceiling
        ):
            raise _conflict()
    key = uuid4().hex
    expiry = int(plan.priced_at.timestamp()) + PREVIEW_SECONDS
    grant = f"{key}.{expiry}.{plan.ceiling}.{plan.fingerprint}"
    signature = _signature(context.peppers, access, edits, grant)
    return JSONResponse(
        {
            "preview_token": f"{grant}.{signature}",
            "idempotency_key": key,
            "expires_at": expiry,
            "destination": plan.route.destination,
            "diff": {"before": plan.before, "after": plan.prompt},
            "estimate": {
                "currency": plan.price.currency,
                "amount": format(plan.amount, "f"),
                "ceiling_minor_units": plan.ceiling,
                "price_version": plan.price.version,
                "input_token_limit": plan.input_bound,
                "output_token_limit": MAX_OUTPUT_TOKENS,
            },
        }
    )


async def _status(
    request: Request, access: ProjectAccess, job_id: UUID, *, content: bool = True
) -> dict:
    """Read one replay job.

    The handle (`content=False`) carries identifiers, state and cost only. It
    skips the policy recheck so that a caller whose access changed during a
    dispatch still learns that the request was accepted. Content always
    requires the full policy.
    """
    expired_column = (Job.lease_until <= sa.func.clock_timestamp()).label("expired")
    scope = (
        Job.project_id == access.project_id,
        Job.actor_id == access.auth.principal.principal_id,
        Job.id == job_id,
        Job.operation == "replay",
    )
    async with read_transaction(get_context(request)) as db:
        if content:
            await _policy(db, request, access)
            row = (
                await db.execute(
                    sa.select(Job, ReplayResult, expired_column)
                    .outerjoin(
                        ReplayResult,
                        sa.and_(
                            ReplayResult.project_id == Job.project_id,
                            ReplayResult.job_id == Job.id,
                            ReplayResult.source_span_id == Job.source_id,
                            trace_is_live(
                                ReplayResult.project_id, ReplayResult.source_trace_id
                            ),
                        ),
                    )
                    .where(*scope)
                )
            ).one_or_none()
        else:
            handle = (
                await db.execute(sa.select(Job, expired_column).where(*scope))
            ).one_or_none()
            row = None if handle is None else (handle[0], None, handle[1])
    if row is None:
        raise not_found()
    job, result, expired = row
    payload = {
        "replay_id": str(job.id),
        "source_span_id": str(job.source_id),
        "state": "uncertain" if job.state == "dispatching" and expired else job.state,
        "currency": job.currency,
        "ceiling_minor_units": job.ceiling_units,
        "actual_minor_units": job.actual_units,
        "result": None,
    }
    if result is not None:
        payload["result"] = {
            "source_trace_id": str(result.source_trace_id),
            "actor_id": str(job.actor_id),
            "preview_hash": job.request_digest.hex(),
            "price_id": str(result.price_id),
            "created_at": utc_text(result.created_at),
            "prompt": result.prompt,
            "output": result.output,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
        }
    return payload


@router.get("/{replay_id}")
async def replay_status(
    replay_id: str, request: Request, access: ReplayAccess
) -> JSONResponse:
    _query(request)
    try:
        job_id = UUID(replay_id)
    except ValueError:
        raise not_found() from None
    return JSONResponse(await _status(request, access, job_id))


@router.post("")
async def confirm(request: Request, access: ReplayAccess) -> JSONResponse:
    edits = await _body(request, Confirmation)
    context = get_context(request)
    matched = _TOKEN.fullmatch(edits.preview_token)
    if matched is None:
        raise _conflict()
    key, expiry, ceiling, fingerprint, signature = matched.groups()
    if (
        request.headers.getlist("idempotency-key") != [key]
        or int(ceiling) > MAX_CEILING_CENTS
        or not hmac.compare_digest(
            signature,
            _signature(
                context.peppers, access, edits, edits.preview_token.rsplit(".", 1)[0]
            ),
        )
    ):
        raise _conflict()
    gateway: Gateway = request.app.state.replay_gateway
    intent = JobIntent(
        access.project_id,
        access.auth.principal.principal_id,
        "replay",
        edits.span_id,
        UUID(hex=key),
        sha256(edits.preview_token.encode("ascii")).digest(),
        "USD",
        int(ceiling),
    )
    plan: Plan | None = None

    async def authorize(db: AsyncSession, _: JobIntent) -> bool:
        nonlocal plan
        await lock_search_project(db, access.project_id, shared=True)
        await _policy(db, request, access)
        plan = await _plan(db, gateway, access.project_id, edits)
        if int(expiry) <= plan.priced_at.timestamp() or fingerprint != plan.fingerprint:
            raise _conflict()
        return True

    def dispatch_guard() -> sa.ColumnElement[bool]:
        assert plan is not None
        now = sa.func.statement_timestamp()
        active_price_id = (
            sa.select(Price.id)
            .where(
                Price.provider == plan.route.provider,
                Price.model == plan.route.model,
                Price.effective_from <= now,
            )
            .order_by(Price.effective_from.desc())
            .limit(1)
            .correlate(None)
            .scalar_subquery()
        )
        valid_price = (
            sa.select(Price.id)
            .where(
                Price.id == active_price_id,
                Price.id == plan.price.id,
                Price.version == plan.price.version,
                Price.currency == plan.price.currency,
                Price.input_per_million == plan.price.input_per_million,
                Price.output_per_million == plan.price.output_per_million,
                Price.effective_from == plan.price.effective_from,
                Price.effective_until.is_not_distinct_from(plan.price.effective_until),
                sa.or_(Price.effective_until.is_(None), Price.effective_until > now),
            )
            .exists()
        )
        return sa.and_(
            now < datetime.fromtimestamp(int(expiry), UTC),
            valid_price,
            _source(intent.project_id, edits)
            .where(Span.created_at == plan.source_created_at)
            .exists(),
            sa.select(Project.id)
            .where(
                Project.id == intent.project_id,
                Project.replay_enabled,
                Project.search_text_enabled,
            )
            .exists(),
            _session_live(request, access),
        )

    # Already committed duplicates can read their handle even at worker capacity.
    async with read_transaction(context) as db:
        await _policy(db, request, access)
        existing_id = await db.scalar(
            sa.select(Job.id).where(
                Job.project_id == intent.project_id,
                Job.actor_id == intent.actor_id,
                Job.operation == "replay",
                Job.idempotency_digest == sha256(key.encode("ascii")).digest(),
                Job.request_digest == intent.request_digest,
            )
        )
    if existing_id is not None:
        return JSONResponse(
            await _status(request, access, existing_id, content=False),
            status_code=202,
        )
    try:
        jobs = JobService(
            context.session_factory,
            authorize=authorize,
            lease_duration=timedelta(seconds=LEASE_SECONDS),
        )
        send_deadline = asyncio.get_running_loop().time() + LEASE_SECONDS
        job_id, lease = await jobs.dispatch_once(
            intent, key, dispatch_guard=dispatch_guard
        )
        if lease is not None:
            assert plan is not None
            await _dispatch(jobs, lease, gateway, plan, edits, send_deadline)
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
    # Everything after the dispatch commit is unrecoverable by a retry. Return only
    # the handle, without a policy recheck: a 404 here would hide a sent request.
    return JSONResponse(
        await _status(request, access, job_id, content=False), status_code=202
    )


async def _dispatch(
    jobs: JobService,
    lease: Lease,
    gateway: Gateway,
    plan: Plan,
    edits: ReplayEdits,
    send_deadline: float,
) -> None:
    try:
        await _send_and_settle(jobs, lease, gateway, plan, edits, send_deadline)
    except (GatewayError, TimeoutError):
        await jobs.mark_uncertain(lease)
    except Exception:  # noqa: BLE001 - any failure leaves the outcome unknown
        # Never leave the job dispatching; hold the reservation instead, then
        # surface only a generic error.
        with contextlib.suppress(Exception):
            await jobs.mark_uncertain(lease)
        raise ApiError(503, "temporarily_unavailable") from None


async def _send_and_settle(
    jobs: JobService,
    lease: Lease,
    gateway: Gateway,
    plan: Plan,
    edits: ReplayEdits,
    send_deadline: float,
) -> None:
    now = asyncio.get_running_loop().time()
    if now >= send_deadline:
        raise TimeoutError
    deadline = min(send_deadline, now + TIMEOUT_SECONDS)
    async with asyncio.timeout_at(deadline):
        completion = await gateway.complete(
            plan.route, plan.prompt, MAX_OUTPUT_TOKENS, deadline=deadline
        )
    if not (
        0 <= completion.input_tokens <= plan.input_bound
        and 0 <= completion.output_tokens <= MAX_OUTPUT_TOKENS
    ):
        raise GatewayError("usage exceeds authorized bounds")
    _, _, amount = estimate(
        completion.input_tokens, completion.output_tokens, plan.priced_at, plan.price
    )
    assert amount is not None
    output = _clean(gateway, completion.text, MAX_OUTPUT_BYTES)

    async def save_result(db: AsyncSession) -> None:
        await lock_search_project(db, lease.project_id, shared=True)
        source_exists = await db.scalar(
            sa.select(
                _source(lease.project_id, edits)
                .where(Span.created_at == plan.source_created_at)
                .exists()
            )
        )
        if source_exists:
            db.add(
                ReplayResult(
                    project_id=lease.project_id,
                    job_id=lease.job_id,
                    source_span_id=edits.span_id,
                    source_trace_id=edits.trace_id,
                    price_id=plan.price.id,
                    input_tokens=completion.input_tokens,
                    output_tokens=completion.output_tokens,
                    prompt=plan.prompt,
                    output=output,
                )
            )

    await jobs.complete(
        lease,
        actual_units=_cents(amount),
        result_id=lease.job_id,
        save_result=save_result,
    )
