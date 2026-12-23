"""Short, committed transactions around a single possible external dispatch."""

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.admission import AdmissionBusy
from app.db.models import Job, Membership, Principal, ProjectJobBudget, Span
from app.ingest.search_text import lock_search_project
from app.lifecycle_scope import trace_is_live

_MAX_UNITS = (1 << 63) - 1
_KEY = re.compile(r"[!-~]{1,128}")
_CURRENCY = re.compile(r"[A-Z]{3}")
Operation = Literal["replay", "evaluation", "judge"]
# Operations that call a provider inline. They share the dispatch slots.
_INLINE = ("replay", "judge")
REPLAY_GLOBAL_SLOTS = 4
REPLAY_ACTOR_SLOTS = 2
# Allow an hour after lease expiry, well beyond the gateway's 10-second deadline.
SETTLEMENT_LEASE_GRACE = timedelta(hours=1)


class IdempotencyConflict(Exception):
    """The API caller maps this to HTTP 409."""


class BudgetExceeded(Exception):
    """The project budget is missing, incompatible or insufficient."""


class JobForbidden(Exception):
    """Current project membership or feature authorization does not allow work."""


class JobSettlementError(Exception):
    """A safe, operator-facing refusal."""


@dataclass(frozen=True, slots=True)
class JobIntent:
    project_id: UUID
    actor_id: UUID
    operation: Operation
    source_id: UUID
    grant_id: UUID
    request_digest: bytes
    currency: str
    ceiling_units: int

    def __post_init__(self) -> None:
        if self.operation not in ("replay", "evaluation", "judge"):
            raise ValueError("unsupported job operation")
        if not isinstance(self.request_digest, bytes) or len(self.request_digest) != 32:
            raise ValueError("expected a 32-byte request digest")
        if not _CURRENCY.fullmatch(self.currency):
            raise ValueError("expected a three-letter currency code")
        _validate_units(self.ceiling_units)


@dataclass(frozen=True, slots=True)
class Lease:
    project_id: UUID
    job_id: UUID
    version: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ClaimCancelled:
    """The claim consumed a revoked job, so more work may still be runnable."""

    grant_id: UUID


@dataclass(frozen=True, slots=True)
class JobSnapshot:
    id: UUID
    state: str
    lease_version: int
    dispatched_at: datetime | None
    actual_units: int | None
    result_id: UUID | None


def _validate_units(units: int) -> None:
    if type(units) is not int or not 0 <= units <= _MAX_UNITS:
        raise ValueError("expected nonnegative integer minor units within BIGINT range")


class JobService:
    """The trusted caller supplies the operation-specific policy and spend ceiling."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        authorize: Callable[[AsyncSession, JobIntent], Awaitable[bool]],
        lease_duration: timedelta = timedelta(seconds=60),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not timedelta(0) < lease_duration <= timedelta(minutes=15):
            raise ValueError("lease duration must be positive and at most 15 minutes")
        self._sessions = sessions
        self._authorize = authorize
        self._lease_duration = lease_duration
        self._clock = clock

    @asynccontextmanager
    async def _transaction(self, project_id: UUID) -> AsyncIterator[AsyncSession]:
        async with self._sessions.begin() as db:
            await lock_search_project(db, project_id, shared=True)
            yield db

    async def _now(self, db: AsyncSession) -> datetime:
        if self._clock is None:
            return (await db.execute(sa.select(sa.func.clock_timestamp()))).scalar_one()
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("job clock must return an aware datetime")
        return now

    @staticmethod
    def _eligible_actor(intent: JobIntent) -> sa.Exists:
        return (
            sa.select(Membership.principal_id)
            .join(Principal, Principal.id == Membership.principal_id)
            .where(
                Membership.project_id == intent.project_id,
                Membership.principal_id == intent.actor_id,
                Membership.role.in_(("operator", "admin")),
                Principal.disabled_at.is_(None),
            )
            .exists()
        )

    async def _authorized(self, db: AsyncSession, intent: JobIntent) -> bool:
        if not await db.scalar(sa.select(self._eligible_actor(intent))):
            return False
        if intent.operation == "replay" and await db.scalar(
            sa.select(
                sa.select(Span.span_id)
                .where(
                    Span.project_id == intent.project_id,
                    Span.span_id == intent.source_id,
                    ~trace_is_live(Span.project_id, Span.trace_id),
                )
                .exists()
            )
        ):
            return False
        return await self._authorize(db, intent) is True

    async def _lock_budget(
        self, db: AsyncSession, project_id: UUID
    ) -> ProjectJobBudget:
        budget = await db.scalar(
            sa.select(ProjectJobBudget)
            .where(ProjectJobBudget.project_id == project_id)
            .with_for_update()
        )
        if budget is None:
            raise BudgetExceeded
        return budget

    async def enqueue(self, intent: JobIntent, idempotency_key: str) -> UUID:
        job_id, _ = await self._submit(intent, idempotency_key, dispatch_guard=None)
        return job_id

    async def dispatch_once(
        self,
        intent: JobIntent,
        idempotency_key: str,
        *,
        dispatch_guard: Callable[[], sa.ColumnElement[bool]],
    ) -> tuple[UUID, Lease | None]:
        """Commit a reservation and a single dispatch marker for an inline call.

        Only the first successful commit returns a lease. The caller
        authenticates duplicates before loading the original handle.
        """
        if intent.operation not in _INLINE:
            raise ValueError("inline dispatch requires a replay or a judge")
        return await self._submit(
            intent, idempotency_key, dispatch_guard=dispatch_guard
        )

    async def _admit_replay(self, db: AsyncSession, intent: JobIntent) -> None:
        # All inline dispatch markers serialize here, across projects. The
        # marker keeps its share after commit without pinning a connection
        # during provider I/O. Settlement or expiry frees the share.
        await db.execute(
            sa.select(
                sa.func.pg_advisory_xact_lock(
                    sa.func.hashtextextended("replay-dispatch", 0)
                )
            )
        )
        active = (
            await db.execute(
                sa.select(Job.project_id, Job.actor_id)
                .where(
                    Job.operation.in_(_INLINE),
                    Job.state == "dispatching",
                    Job.lease_until > await self._now(db),
                )
                .limit(REPLAY_GLOBAL_SLOTS)
            )
        ).all()
        if (
            len(active) == REPLAY_GLOBAL_SLOTS
            or active.count((intent.project_id, intent.actor_id)) >= REPLAY_ACTOR_SLOTS
        ):
            raise AdmissionBusy

    async def _submit(
        self,
        intent: JobIntent,
        idempotency_key: str,
        *,
        dispatch_guard: Callable[[], sa.ColumnElement[bool]] | None,
    ) -> tuple[UUID, Lease | None]:
        if not _KEY.fullmatch(idempotency_key):
            raise ValueError(
                "idempotency key must be 1 to 128 visible ASCII characters"
            )
        key_digest = sha256(idempotency_key.encode("ascii")).digest()
        dispatch = dispatch_guard is not None
        async with self._transaction(intent.project_id) as db:
            if dispatch:
                await db.execute(sa.text("SET LOCAL statement_timeout = '2s'"))
            # Serialize submissions and settlements for this project. The repeat
            # lookup deliberately takes no job lock, so it cannot block settlement.
            budget = await self._lock_budget(db, intent.project_id)
            if not dispatch and not await self._authorized(db, intent):
                raise JobForbidden
            existing = await db.scalar(
                sa.select(Job).where(
                    Job.project_id == intent.project_id,
                    Job.actor_id == intent.actor_id,
                    Job.operation == intent.operation,
                    Job.idempotency_digest == key_digest,
                )
            )
            if existing is not None:
                if existing.request_digest != intent.request_digest:
                    raise IdempotencyConflict
                if dispatch and not await db.scalar(
                    sa.select(self._eligible_actor(intent))
                ):
                    raise JobForbidden
                return existing.id, None
            if dispatch and not await self._authorized(db, intent):
                raise JobForbidden
            available = budget.limit_units - budget.spent_units - budget.held_units
            if intent.currency != budget.currency or intent.ceiling_units > available:
                raise BudgetExceeded
            if dispatch:
                await self._admit_replay(db, intent)

            job_id = uuid4()
            now = await self._now(db)
            lease = (
                Lease(intent.project_id, job_id, 1, now + self._lease_duration)
                if dispatch
                else None
            )
            budget.held_units += intent.ceiling_units
            db.add(
                Job(
                    project_id=intent.project_id,
                    id=job_id,
                    actor_id=intent.actor_id,
                    operation=intent.operation,
                    source_id=intent.source_id,
                    grant_id=intent.grant_id,
                    idempotency_digest=key_digest,
                    request_digest=intent.request_digest,
                    currency=budget.currency,
                    ceiling_units=intent.ceiling_units,
                    state="dispatching" if lease else "queued",
                    lease_version=lease.version if lease else 0,
                    lease_until=lease.expires_at if lease else None,
                    dispatched_at=now if lease else None,
                    created_at=now,
                )
            )
            if lease and dispatch_guard is not None:
                await db.flush()
                # All predicates share the final PostgreSQL statement snapshot.
                if not await db.scalar(
                    sa.select(
                        sa.and_(
                            self._eligible_actor(intent),
                            sa.func.statement_timestamp() < lease.expires_at,
                            dispatch_guard(),
                        )
                    )
                ):
                    raise JobForbidden
            return job_id, lease

    async def get(
        self, project_id: UUID, actor_id: UUID, job_id: UUID
    ) -> JobSnapshot | None:
        async with self._sessions() as db:
            job = await db.scalar(
                sa.select(Job).where(
                    Job.project_id == project_id,
                    Job.actor_id == actor_id,
                    Job.id == job_id,
                )
            )
            if job is None:
                return None
            return JobSnapshot(
                job.id,
                job.state,
                job.lease_version,
                job.dispatched_at,
                job.actual_units,
                job.result_id,
            )

    async def _expired(
        self,
        db: AsyncSession,
        project_id: UUID,
        operation: Operation,
        state: str,
        now: datetime,
    ) -> Job | None:
        return await db.scalar(
            sa.select(Job)
            .where(
                Job.project_id == project_id,
                Job.operation == operation,
                Job.state == state,
                Job.lease_until <= now,
            )
            .order_by(Job.lease_until, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )

    async def claim(
        self, project_id: UUID, *, operation: Operation
    ) -> tuple[Lease, JobIntent] | ClaimCancelled | None:
        """Make one bounded recovery pass and claim at most one runnable job."""
        async with self._transaction(project_id) as db:
            now = await self._now(db)
            abandoned = await self._expired(
                db, project_id, operation, "dispatching", now
            )
            if abandoned is not None:
                abandoned.state = "uncertain"
                abandoned.lease_until = None

            job = await self._expired(db, project_id, operation, "leased", now)
            if job is None:
                job = await db.scalar(
                    sa.select(Job)
                    .where(
                        Job.project_id == project_id,
                        Job.operation == operation,
                        Job.state == "queued",
                    )
                    .order_by(Job.created_at, Job.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            if job is None:
                return None

            intent = self._intent(job)
            if not await self._authorized(db, intent):
                budget = await self._lock_budget(db, project_id)
                self._settle(job, budget, "cancelled", 0, None)
                return ClaimCancelled(intent.grant_id)
            # Read the clock first: a query between these assignments would flush
            # a leased job without a lease expiry.
            lease_until = await self._now(db) + self._lease_duration
            job.state = "leased"
            job.lease_version += 1
            job.lease_until = lease_until
            return Lease(project_id, job.id, job.lease_version, job.lease_until), intent

    @staticmethod
    def _intent(job: Job) -> JobIntent:
        return JobIntent(
            job.project_id,
            job.actor_id,
            job.operation,
            job.source_id,
            job.grant_id,
            job.request_digest,
            job.currency,
            job.ceiling_units,
        )

    async def _lock_job(
        self, db: AsyncSession, project_id: UUID, job_id: UUID, version: int
    ) -> Job | None:
        return await db.scalar(
            sa.select(Job)
            .where(
                Job.project_id == project_id,
                Job.id == job_id,
                Job.lease_version == version,
            )
            .with_for_update()
        )

    async def _lease_live(self, db: AsyncSession, job: Job) -> bool:
        return job.lease_until is not None and job.lease_until > await self._now(db)

    async def begin_dispatch(self, lease: Lease) -> bool:
        """Only a successful return permits one external attempt."""
        async with self._transaction(lease.project_id) as db:
            job = await self._lock_job(
                db, lease.project_id, lease.job_id, lease.version
            )
            if (
                job is None
                or job.state != "leased"
                or not await self._lease_live(db, job)
            ):
                return False
            intent = self._intent(job)
            if await self._authorized(db, intent):
                # Check the role again at the write, after any grant lookup.
                now = (
                    sa.func.statement_timestamp()
                    if self._clock is None
                    else await self._now(db)
                )
                dispatched = await db.scalar(
                    sa.update(Job)
                    .where(
                        Job.project_id == lease.project_id,
                        Job.id == lease.job_id,
                        Job.lease_version == lease.version,
                        Job.lease_until > now,
                        self._eligible_actor(intent),
                    )
                    .values(state="dispatching", dispatched_at=now)
                    .returning(Job.id)
                    .execution_options(synchronize_session=False)
                )
                if dispatched is not None:
                    return True
            if await self._lease_live(db, job):
                budget = await self._lock_budget(db, job.project_id)
                self._settle(job, budget, "cancelled", 0, None)
            return False

    async def cancel_queued(
        self, project_id: UUID, job_id: UUID, *, operation: Operation
    ) -> bool:
        """Settle a job that no worker has claimed. The caller authorizes it."""
        async with self._transaction(project_id) as db:
            job = await db.scalar(
                sa.select(Job)
                .where(
                    Job.project_id == project_id,
                    Job.id == job_id,
                    Job.operation == operation,
                )
                .with_for_update()
            )
            if job is None or job.state != "queued":
                return False
            budget = await self._lock_budget(db, project_id)
            self._settle(job, budget, "cancelled", 0, None)
            return True

    async def cancel_unauthorized(self, lease: Lease) -> bool:
        """Settle a live lease whose actor or feature authorization has ended."""
        async with self._transaction(lease.project_id) as db:
            job = await self._lock_job(
                db, lease.project_id, lease.job_id, lease.version
            )
            if (
                job is None
                or job.state != "leased"
                or not await self._lease_live(db, job)
                or await self._authorized(db, self._intent(job))
            ):
                return False
            budget = await self._lock_budget(db, job.project_id)
            self._settle(job, budget, "cancelled", 0, None)
            return True

    async def mark_uncertain(self, lease: Lease) -> bool:
        async with self._transaction(lease.project_id) as db:
            await db.execute(sa.text("SET LOCAL statement_timeout = '2s'"))
            job = await self._lock_job(
                db, lease.project_id, lease.job_id, lease.version
            )
            if (
                job is None
                or job.state != "dispatching"
                or not await self._lease_live(db, job)
            ):
                return False
            job.state = "uncertain"
            job.lease_until = None
            return True

    async def complete(
        self,
        lease: Lease,
        *,
        actual_units: int,
        succeeded: bool = True,
        result_id: UUID | None = None,
        save_result: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> bool:
        _validate_units(actual_units)
        async with self._transaction(lease.project_id) as db:
            if save_result is not None:
                await db.execute(sa.text("SET LOCAL statement_timeout = '2s'"))
            job = await self._lock_job(
                db, lease.project_id, lease.job_id, lease.version
            )
            if job is None or not await self._lease_live(db, job):
                return False
            if job.state == "leased":
                # Only offline evaluations can succeed without a dispatch.
                if actual_units or (
                    succeeded and (job.operation != "evaluation" or job.ceiling_units)
                ):
                    return False
            elif job.state != "dispatching":
                return False
            budget = await self._lock_budget(db, job.project_id)
            if not await self._lease_live(db, job):
                return False
            outcome = "succeeded" if succeeded else "failed"
            self._settle(job, budget, outcome, actual_units, result_id)
            if save_result is not None:
                if result_id is None:
                    raise ValueError("result publication requires a result ID")
                await save_result(db)
            return True

    async def reconcile(
        self,
        project_id: UUID,
        job_id: UUID,
        version: int,
        *,
        actual_units: int,
        succeeded: bool,
        result_id: UUID | None = None,
    ) -> bool:
        """Settle a definitively resolved uncertainty. Never make it claimable."""
        _validate_units(actual_units)
        async with self._transaction(project_id) as db:
            job = await self._lock_job(db, project_id, job_id, version)
            if job is None or job.state != "uncertain":
                return False
            budget = await self._lock_budget(db, project_id)
            outcome = "succeeded" if succeeded else "failed"
            self._settle(job, budget, outcome, actual_units, result_id)
            return True

    async def settle_provider_job(
        self, project_id: UUID, job_id: UUID, *, actual_units: int, apply: bool
    ) -> tuple[str, int, int]:
        """Preview or record a verified charge as the schema owner."""
        _validate_units(actual_units)
        async with self._transaction(project_id) as db:
            version = await db.scalar(
                sa.select(Job.lease_version).where(
                    Job.project_id == project_id,
                    Job.id == job_id,
                    Job.operation.in_(_INLINE),
                    Job.currency == "USD",
                )
            )
            job = (
                await self._lock_job(db, project_id, job_id, version)
                if version is not None
                else None
            )
            if job is None or job.state not in ("uncertain", "dispatching"):
                raise JobSettlementError(
                    "No matching uncertain or dispatching provider job"
                )
            state = job.state
            if state == "dispatching":
                now = await db.scalar(sa.select(sa.func.clock_timestamp()))
                if (
                    job.lease_until is None
                    or job.lease_until > now - SETTLEMENT_LEASE_GRACE
                ):
                    raise JobSettlementError(
                        "Dispatch lease must be expired for at least one hour"
                    )
            if actual_units > job.ceiling_units:
                raise JobSettlementError("Spent cents exceed the reservation")
            if apply:
                budget = await self._lock_budget(db, project_id)
                if state == "dispatching":
                    job.state = "uncertain"
                    job.lease_version += 1
                self._settle(job, budget, "failed", actual_units, None)
            return state, job.ceiling_units, version

    @staticmethod
    def _settle(
        job: Job,
        budget: ProjectJobBudget,
        outcome: str,
        actual_units: int,
        result_id: UUID | None,
    ) -> None:
        if actual_units > job.ceiling_units:
            raise BudgetExceeded
        if result_id is not None and outcome != "succeeded":
            raise ValueError("only a successful job can have a result")
        budget.held_units -= job.ceiling_units
        budget.spent_units += actual_units
        job.state = outcome
        job.actual_units = actual_units
        job.lease_until = None
        job.result_id = result_id
