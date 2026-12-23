"""Execute queued regression runs with bounded CPU, outside the event loop.

Claiming, authorization and settlement belong to the NT-21 job service. This
module adds what the evaluators leave to a caller: it re-authorizes snapshot
reads, counts every position in the denominator, records evaluator versions,
runs the scoring on a small thread pool under a wall-clock allowance and writes
the complete result set with the settlement in one transaction.

A run never calls a provider, and its reservation is zero.
"""

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import datasets
from app.db.errors import is_database_unavailable
from app.db.models import (
    DatasetCaptureContent,
    DatasetRevision,
    EvalResult,
    EvalRun,
    EvalRunOutput,
    EvalSummary,
    Job,
    Membership,
    Principal,
)
from app.evaluation.compare import (
    SKIP_TOMBSTONED,
    SKIP_UNREADABLE,
    Case,
    Row,
    case_outcomes,
    evaluate_cases,
    summarize,
)
from app.evaluation.runs import worker_authorize
from app.ingest.search_text import lock_search_project
from app.jobs.service import ClaimCancelled, JobService, Lease
from app.lifecycle_scope import revision_is_clean
from app.read.search import search_enabled

logger = logging.getLogger("noinxtrace.evaluation")

LEASE_SECONDS = 120
CPU_SECONDS = 30.0
MAX_ATTEMPTS = 3
DRAIN_LIMIT = 8
MAX_DRAINERS = 4
SCORING_THREADS = 2
PROJECT_PAGE = 32
RECOVERY_SECONDS = 5.0
# Client deadline for one scan page, above its 5-second statement timeout.
SCAN_SECONDS = 10.0


class StaleSnapshot(Exception):
    """Capture availability changed between loading and saving."""


class RunNotAuthorized(Exception):
    """The actor lost the right to run or read between claim and save."""


class AttemptsExhausted(Exception):
    """Workers have already lost the run's lease too many times."""


@dataclass(frozen=True, slots=True)
class Plan:
    run: EvalRun
    cases: list[Case]
    outputs: dict[int, object]
    baseline: dict[int, str] | None
    readable_snapshots: frozenset[int]


async def _eligible(db: AsyncSession, project_id: UUID, actor_id: UUID) -> bool:
    return bool(
        await db.scalar(
            sa.select(
                sa.select(Membership.principal_id)
                .join(Principal, Principal.id == Membership.principal_id)
                .where(
                    Membership.project_id == project_id,
                    Membership.principal_id == actor_id,
                    Membership.role.in_(("operator", "admin")),
                    Principal.disabled_at.is_(None),
                )
                .exists()
            )
        )
    )


async def runnable_projects(
    sessions: async_sessionmaker[AsyncSession], after: UUID | None
) -> list[UUID]:
    """One page of projects with an evaluation job a claim could act on now.

    A job under a live lease is not listed: its worker still owns it.
    """
    query = (
        sa.select(Job.project_id)
        .distinct()
        .where(
            Job.operation == "evaluation",
            # Matches the partial index over unfinished jobs.
            Job.state.in_(("queued", "leased", "dispatching")),
            sa.or_(
                Job.state == "queued",
                Job.lease_until <= sa.func.statement_timestamp(),
            ),
        )
        .order_by(Job.project_id)
        .limit(PROJECT_PAGE)
    )
    if after is not None:
        query = query.where(Job.project_id > after)
    async with sessions.begin() as db:
        await db.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
        return list(await db.scalars(query))


class EvalRunner:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        executor: ThreadPoolExecutor | None = None,
        lease_seconds: float = LEASE_SECONDS,
        cpu_seconds: float = CPU_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
        recovery_seconds: float = RECOVERY_SECONDS,
        scan_seconds: float = SCAN_SECONDS,
    ) -> None:
        self._sessions = sessions
        self._owns_executor = executor is None
        self._executor = executor
        self._cpu_seconds = cpu_seconds
        self._max_attempts = max_attempts
        self._recovery_seconds = recovery_seconds
        self._scan_seconds = scan_seconds
        self._recovery: asyncio.Task[None] | None = None
        self._jobs = JobService(
            sessions,
            authorize=worker_authorize,
            lease_duration=timedelta(seconds=lease_seconds),
        )
        self._drainers: dict[UUID, asyncio.Task[None]] = {}
        self._pending: dict[UUID, None] = {}
        self._closed = False

    @property
    def jobs(self) -> JobService:
        return self._jobs

    def start_recovery(self) -> None:
        """Keep scanning stored jobs, since a wake is lost with its process.

        A claim or a drain that failed while the database was away also drops
        its wake. The scan only wakes drainers: claims, leases and fencing
        decide what runs, so several processes may scan at once.
        """
        if not self._closed and self._recovery is None:
            self._recovery = asyncio.create_task(self._scan_forever())

    async def _scan_forever(self) -> None:
        # A driver may turn a cancellation into an error, so check the flag too.
        while not self._closed:
            try:
                after = None
                while not self._closed:
                    # The server's statement timeout cannot end a silent network.
                    async with asyncio.timeout(self._scan_seconds):
                        projects = await runnable_projects(self._sessions, after)
                    for project_id in projects:
                        self.wake(project_id)
                    if len(projects) < PROJECT_PAGE:
                        break
                    after = projects[-1]
            except Exception as error:  # noqa: BLE001 - the next scan tries again
                logger.error("evaluation scan failed type=%s", type(error).__name__)
            if not self._closed:
                await asyncio.sleep(self._recovery_seconds)

    def wake(self, project_id: UUID) -> None:
        """Coalesce wakes until a drainer is available for this project."""
        if not self._closed:
            self._pending[project_id] = None
            self._start_pending()

    def _start_pending(self) -> None:
        if len(self._drainers) >= MAX_DRAINERS:
            return
        for project_id in tuple(self._pending):
            if len(self._drainers) >= MAX_DRAINERS:
                break
            if project_id in self._drainers:
                continue
            del self._pending[project_id]
            self._drainers[project_id] = asyncio.create_task(
                self._drain_quietly(project_id)
            )

    async def _drain_quietly(self, project_id: UUID) -> None:
        try:
            handled = await self.drain(project_id)
            if len(handled) == DRAIN_LIMIT and not self._closed:
                self._pending[project_id] = None
        except Exception as error:  # noqa: BLE001 - recovery claims the work again
            logger.error("evaluation drain failed type=%s", type(error).__name__)
        finally:
            del self._drainers[project_id]
            self._start_pending()

    async def aclose(self) -> None:
        self._closed = True
        self._pending.clear()
        tasks = list(self._drainers.values())
        if self._recovery is not None:
            tasks.append(self._recovery)
            self._recovery = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._drainers.clear()
        if self._owns_executor and self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _pool(self) -> ThreadPoolExecutor:
        # A few threads bound the aggregate CPU that regression runs can take.
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=SCORING_THREADS, thread_name_prefix="noinxtrace-eval"
            )
        return self._executor

    async def drain(self, project_id: UUID, *, limit: int = DRAIN_LIMIT) -> list[UUID]:
        """Run up to ``limit`` claimable runs of the project, oldest first."""
        handled = []
        for _ in range(limit):
            run_id = await self.run_next(project_id)
            if run_id is None:
                break
            handled.append(run_id)
        return handled

    async def run_next(self, project_id: UUID) -> UUID | None:
        """Return the ID of a handled run, including a revoked run, or None if idle."""
        claimed = await self._jobs.claim(project_id, operation="evaluation")
        if claimed is None:
            return None
        if isinstance(claimed, ClaimCancelled):
            return claimed.grant_id
        lease, intent = claimed
        try:
            if lease.version > self._max_attempts:
                raise AttemptsExhausted
            for attempt in range(2):
                try:
                    await self._execute(lease, intent.actor_id, intent.grant_id)
                    break
                except StaleSnapshot:
                    if attempt:
                        raise
        except RunNotAuthorized:
            await self._jobs.cancel_unauthorized(lease)
        except Exception as error:  # noqa: BLE001 - retry or settle the failed run
            logger.error("evaluation failed type=%s", type(error).__name__)
            if is_database_unavailable(error):
                # Recovery retries after expiry under a new lease version.
                return intent.grant_id
            try:
                await self._jobs.complete(lease, actual_units=0, succeeded=False)
            except Exception as settle:  # noqa: BLE001
                # The lease expires and a later claim retries or gives up.
                logger.error("evaluation settle failed type=%s", type(settle).__name__)
        return intent.grant_id

    async def _load(self, project_id: UUID, actor_id: UUID, run_id: UUID) -> Plan:
        async with self._sessions() as db, db.begin():
            await db.execute(
                sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            await db.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
            run = await db.scalar(
                sa.select(EvalRun).where(
                    EvalRun.project_id == project_id,
                    EvalRun.id == run_id,
                    EvalRun.actor_id == actor_id,
                    revision_is_clean(EvalRun.project_id, EvalRun.revision_id),
                )
            )
            if run is None or not await _eligible(db, project_id, actor_id):
                raise RunNotAuthorized
            dataset_id = await db.scalar(
                sa.select(DatasetRevision.dataset_id).where(
                    DatasetRevision.project_id == project_id,
                    DatasetRevision.id == run.revision_id,
                )
            )
            # Snapshot content needs the content policy: an operator or admin on
            # a project with search opted in. Otherwise it is unavailable.
            read_content = await search_enabled(db, project_id)
            revision = await datasets.read_revision(
                db,
                project_id,
                dataset_id,
                run.revision_id,
                may_read_content=read_content,
            )
            if revision is None or len(revision["cases"]) != run.case_count:
                raise RuntimeError("dataset revision unavailable")
            cases, readable = [], set()
            for item in revision["cases"]:
                position = item["position"]
                if item["provenance"] == "synthetic":
                    cases.append(Case(position, None, item["expected_output"]))
                elif item["lineage_status"] != "available":
                    cases.append(Case(position, SKIP_TOMBSTONED))
                elif "expected_output" not in item:
                    cases.append(Case(position, SKIP_UNREADABLE))
                else:
                    cases.append(Case(position, None, item["expected_output"]))
                    readable.add(position)
            stored = await db.execute(
                sa.select(EvalRunOutput.position, EvalRunOutput.output).where(
                    EvalRunOutput.project_id == project_id,
                    EvalRunOutput.run_id == run_id,
                )
            )
            outputs = {position: output for position, output in stored}
            baseline = None
            if run.baseline_run_id is not None:
                baseline = await self._baseline(db, project_id, run)
        return Plan(run, cases, outputs, baseline, frozenset(readable))

    @staticmethod
    async def _baseline(
        db: AsyncSession, project_id: UUID, run: EvalRun
    ) -> dict[int, str]:
        rows = await db.execute(
            sa.select(EvalResult.position, EvalResult.status)
            .join(
                EvalSummary,
                sa.and_(
                    EvalSummary.project_id == EvalResult.project_id,
                    EvalSummary.run_id == EvalResult.run_id,
                ),
            )
            .where(
                EvalResult.project_id == project_id,
                EvalResult.run_id == run.baseline_run_id,
            )
        )
        outcomes = case_outcomes((position, status) for position, status in rows)
        if len(outcomes) != run.case_count:
            raise RuntimeError("baseline unavailable")
        return outcomes

    async def _execute(self, lease: Lease, actor_id: UUID, run_id: UUID) -> None:
        plan = await self._load(lease.project_id, actor_id, run_id)
        loop = asyncio.get_running_loop()

        def score() -> list[Row]:
            # The allowance starts here: a run may first wait for a thread.
            return evaluate_cases(
                plan.run.evaluators,
                plan.cases,
                plan.outputs,
                deadline=time.monotonic() + self._cpu_seconds,
            )

        rows = await loop.run_in_executor(self._pool(), score)
        run = plan.run
        summary = summarize(
            run.case_count,
            case_outcomes(rows),
            plan.baseline,
            min_pass_bp=run.min_pass_bp,
            max_regressions=run.max_regressions,
        )

        async def save(db: AsyncSession) -> None:
            # Order the write against turning search off, then confirm that the
            # snapshots read before scoring are exactly the ones still readable.
            await lock_search_project(db, lease.project_id, shared=True)
            if not await _eligible(
                db, lease.project_id, actor_id
            ) or not await db.scalar(
                sa.select(revision_is_clean(lease.project_id, run.revision_id))
            ):
                raise RunNotAuthorized
            now_readable: set[int] = set()
            if await search_enabled(db, lease.project_id):
                live = await db.execute(
                    sa.select(DatasetCaptureContent.position).where(
                        DatasetCaptureContent.project_id == lease.project_id,
                        DatasetCaptureContent.revision_id == run.revision_id,
                    )
                )
                now_readable = {position for (position,) in live}
            if plan.readable_snapshots != now_readable & plan.readable_snapshots:
                raise StaleSnapshot
            await db.execute(
                sa.insert(EvalResult.__table__),
                [
                    {
                        "project_id": lease.project_id,
                        "run_id": run_id,
                        "position": row.position,
                        "evaluator_index": row.evaluator_index,
                        "kind": row.kind,
                        "version": row.version,
                        "status": row.status,
                        "code": row.code,
                    }
                    for row in rows
                ],
            )
            await db.execute(
                sa.insert(EvalSummary.__table__),
                {
                    "project_id": lease.project_id,
                    "run_id": run_id,
                    "case_count": run.case_count,
                    "outcome": summary.outcome,
                    "pass_count": summary.pass_count,
                    "fail_count": summary.fail_count,
                    "error_count": summary.error_count,
                    "skipped_count": summary.skipped_count,
                    "regressed_count": len(summary.regressed_positions),
                    "reasons": list(summary.reasons),
                },
            )

        await self._jobs.complete(
            lease,
            actual_units=0,
            succeeded=True,
            result_id=run_id,
            save_result=save,
        )
