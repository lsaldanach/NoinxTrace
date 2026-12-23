"""Job races and recovery against disposable PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import cli
from app.db.models import Job, Membership, Principal, Project, ProjectJobBudget
from app.db.session import create_session_factory
from app.jobs.service import (
    BudgetExceeded,
    IdempotencyConflict,
    JobForbidden,
    JobIntent,
    JobService,
)
from app.read.cursors import utc_text

LEASE_DURATION = timedelta(seconds=30)


class Clock:
    now = datetime.fromisoformat("2025-01-01T00:00:00+00:00")

    def __call__(self):
        return self.now

    def expire_lease(self):
        self.now += LEASE_DURATION


@asynccontextmanager
async def job_store(url, *, limit=100):
    engine = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(engine)
    clock = Clock()
    actor, other_actor = uuid4(), uuid4()
    first_project, second_project = uuid4(), uuid4()
    intent = JobIntent(
        first_project,
        actor,
        "replay",
        uuid4(),
        uuid4(),
        sha256(b"synthetic request").digest(),
        "USD",
        70,
    )
    granted = {intent.grant_id}

    async def authorize(db, request):
        return request.grant_id in granted

    try:
        async with sessions.begin() as db:
            for project_id in (first_project, second_project):
                db.add(Project(id=project_id, name="Synthetic project"))
            for index, actor_id in enumerate((actor, other_actor)):
                db.add(
                    Principal(
                        id=actor_id,
                        username=f"synthetic-{index}",
                        password_hash="$argon2id$synthetic-placeholder",
                        created_at=clock(),
                    )
                )
            await db.flush()
            for project_id in (first_project, second_project):
                db.add(
                    ProjectJobBudget(
                        project_id=project_id, currency="USD", limit_units=limit
                    )
                )
                for actor_id in (actor, other_actor):
                    db.add(
                        Membership(
                            project_id=project_id,
                            principal_id=actor_id,
                            role="operator",
                            created_at=clock(),
                        )
                    )
        service = JobService(
            sessions, authorize=authorize, clock=clock, lease_duration=LEASE_DURATION
        )
        yield service, sessions, clock, intent, second_project, other_actor, granted
    finally:
        await engine.dispose()


async def accounting(sessions, project_id):
    async with sessions() as db:
        budget = await db.get(ProjectJobBudget, project_id)
        count = await db.scalar(
            sa.select(sa.func.count())
            .select_from(Job)
            .where(Job.project_id == project_id)
        )
        return budget.held_units, budget.spent_units, count


@pytest.fixture
def settlement_cli(migrated_database):
    async def invoke(command, project, *options):
        args = cli._parser().parse_args(
            [command, "--project-id", str(project), *options]
        )
        await cli._run_uncertain_jobs(args)

    return invoke


async def dispatch_fixture(store, intent, key):
    """Dispatch now, then move the job to the time of the test clock.

    The dispatch guard compares the lease with the PostgreSQL clock.
    """
    service, sessions, clock, *_ = store
    started = clock.now
    async with sessions() as db:
        clock.now = await db.scalar(sa.select(sa.func.clock_timestamp()))
    _, lease = await service.dispatch_once(intent, key, dispatch_guard=sa.true)
    clock.now = started
    assert lease is not None
    expires_at = started + LEASE_DURATION
    async with sessions.begin() as db:
        await db.execute(
            sa.update(Job)
            .where(Job.id == lease.job_id)
            .values(dispatched_at=started, lease_until=expires_at)
        )
    return replace(lease, expires_at=expires_at)


def test_owner_lists_and_settles_one_uncertain_job(
    migrated_database, settlement_cli, monkeypatch, capsys
):
    async def exercise():
        async with job_store(migrated_database, limit=150) as store:
            service, sessions, clock, intent, other, *_ = store
            project = intent.project_id
            replay = await dispatch_fixture(store, intent, "replay")
            assert await service.mark_uncertain(replay)
            clock.expire_lease()
            judge = await dispatch_fixture(
                store, replace(intent, operation="judge"), "judge"
            )
            assert await service.mark_uncertain(judge)
            foreign = await dispatch_fixture(
                store, replace(intent, project_id=other), "foreign"
            )
            assert await service.mark_uncertain(foreign)
            monkeypatch.setattr(cli, "UNCERTAIN_JOB_LIMIT", 1)
            await settlement_cli("uncertain-jobs", project)
            lines = capsys.readouterr().out.splitlines()
            assert lines == [
                "job_id\toperation\tstate\tdispatched_at\treserved_cents\tversion",
                f"{replay.job_id}\treplay\tuncertain\t{utc_text(replay.expires_at - LEASE_DURATION)}\t70\t{replay.version}",
                "List limit reached. Settle reviewed jobs to see more.",
            ]
            options = ("--job-id", str(replay.job_id), "--spent-cents", "23")
            await settlement_cli("settle-job", project, *options)
            assert "Would mark" in capsys.readouterr().out
            assert (
                await service.get(project, intent.actor_id, replay.job_id)
            ).state == "uncertain"
            assert await accounting(sessions, project) == (140, 0, 2)

            for rejected_project, job_id, cents, message in (
                (other, replay.job_id, "23", "No matching uncertain"),
                (project, replay.job_id, "71", "exceed the reservation"),
            ):
                with pytest.raises(cli.JobSettlementError, match=message):
                    await settlement_cli(
                        "settle-job",
                        rejected_project,
                        "--job-id",
                        str(job_id),
                        "--spent-cents",
                        cents,
                        "--apply",
                    )
            assert await accounting(sessions, project) == (140, 0, 2)

            await settlement_cli("settle-job", project, *options, "--apply")
            assert "as failed with 23 USD cents spent" in capsys.readouterr().out
            job = await service.get(project, intent.actor_id, replay.job_id)
            assert (job.state, job.actual_units, job.result_id) == ("failed", 23, None)
            assert not await service.complete(replay, actual_units=23)
            assert await service.dispatch_once(
                intent, "replay", dispatch_guard=sa.true
            ) == (replay.job_id, None)
            with pytest.raises(cli.JobSettlementError, match="No matching uncertain"):
                await settlement_cli("settle-job", project, *options, "--apply")
            assert await accounting(sessions, project) == (70, 23, 2)
            assert await accounting(sessions, other) == (70, 0, 1)

            await settlement_cli("uncertain-jobs", project)
            assert capsys.readouterr().out.splitlines()[1:] == [
                f"{judge.job_id}\tjudge\tuncertain\t{utc_text(judge.expires_at - LEASE_DURATION)}\t70\t{judge.version}"
            ]

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("expires_in", "eligible"),
    [
        (timedelta(hours=-2), True),
        (timedelta(minutes=-5), False),
        (timedelta(minutes=5), False),
    ],
    ids=["long-expired", "recently-expired", "live"],
)
def test_owner_settles_only_an_old_dispatch(
    migrated_database, settlement_cli, capsys, expires_in, eligible
):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, clock, intent, *_ = store
            project = intent.project_id
            async with sessions() as db:
                now = await db.scalar(sa.select(sa.func.clock_timestamp()))
            clock.now = now + expires_in - LEASE_DURATION
            lease = await dispatch_fixture(store, intent, "dispatch")
            await settlement_cli("uncertain-jobs", project)
            listed = capsys.readouterr().out.splitlines()[1:]
            options = ("--job-id", str(lease.job_id), "--spent-cents", "23")
            original = await service.get(project, intent.actor_id, lease.job_id)
            assert original.state == "dispatching"
            if not eligible:
                assert listed == []
                for flags in ((), ("--apply",)):
                    with pytest.raises(
                        cli.JobSettlementError, match="expired for at least one hour"
                    ):
                        await settlement_cli("settle-job", project, *options, *flags)
                assert (
                    await service.get(project, intent.actor_id, lease.job_id)
                    == original
                )
                assert await accounting(sessions, project) == (70, 0, 1)
                return

            assert listed == [
                f"{lease.job_id}\treplay\tdispatching\t{utc_text(clock.now)}\t70\t{lease.version}"
            ]
            await settlement_cli("settle-job", project, *options)
            assert f"version {lease.version} (dispatching)" in capsys.readouterr().out
            assert await service.get(project, intent.actor_id, lease.job_id) == original
            assert await accounting(sessions, project) == (70, 0, 1)

            await settlement_cli("settle-job", project, *options, "--apply")
            settled = await service.get(project, intent.actor_id, lease.job_id)
            assert settled == replace(
                original,
                state="failed",
                actual_units=23,
                lease_version=lease.version + 1,
            )
            assert await accounting(sessions, project) == (0, 23, 1)
            save_result = AsyncMock()
            assert not await service.complete(
                lease, actual_units=11, result_id=uuid4(), save_result=save_result
            )
            save_result.assert_not_awaited()
            assert await service.get(project, intent.actor_id, lease.job_id) == settled
            assert await accounting(sessions, project) == (0, 23, 1)

    asyncio.run(exercise())


@pytest.mark.parametrize("state", ["uncertain", "dispatching"])
def test_two_owners_cannot_settle_the_same_version_twice(
    migrated_database, settlement_cli, monkeypatch, state
):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, _, intent, *_ = store
            job = await dispatch_fixture(store, intent, "concurrent")
            if state == "uncertain":
                assert await service.mark_uncertain(job)
            barrier = asyncio.Barrier(2)
            lock_job = JobService._lock_job

            async def simultaneous(*args, **kwargs):
                await asyncio.wait_for(barrier.wait(), timeout=5)
                return await lock_job(*args, **kwargs)

            monkeypatch.setattr(JobService, "_lock_job", simultaneous)
            results = await asyncio.gather(
                *(
                    settlement_cli(
                        "settle-job",
                        intent.project_id,
                        "--job-id",
                        str(job.job_id),
                        "--spent-cents",
                        "23",
                        "--apply",
                    )
                    for _ in range(2)
                ),
                return_exceptions=True,
            )
            assert sum(result is None for result in results) == 1
            assert (
                sum(isinstance(result, cli.JobSettlementError) for result in results)
                == 1
            )
            assert await accounting(sessions, intent.project_id) == (0, 23, 1)

    asyncio.run(exercise())


@pytest.mark.parametrize("command", ["uncertain-jobs", "settle-job"])
def test_runtime_cannot_use_owner_settlement_commands(
    migrated_database, settlement_cli, monkeypatch, command
):
    async def exercise():
        engine = create_async_engine(migrated_database, hide_parameters=True)
        try:
            async with (
                engine.connect() as connection,
                connection.begin() as transaction,
            ):
                role = f"fixture_runtime_{uuid4().hex}"
                await connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
                await connection.exec_driver_sql(
                    f"GRANT USAGE ON SCHEMA public TO {role}"
                )
                await connection.exec_driver_sql(
                    f"GRANT SELECT, UPDATE ON jobs, project_job_budgets TO {role}"
                )
                await connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
                monkeypatch.setattr(
                    cli,
                    "create_database_engine",
                    lambda: SimpleNamespace(dispose=AsyncMock()),
                )
                monkeypatch.setattr(
                    cli,
                    "create_session_factory",
                    lambda _: async_sessionmaker(connection),
                )
                options = (
                    ("--job-id", str(uuid4()), "--spent-cents", "0", "--apply")
                    if command == "settle-job"
                    else ()
                )
                with pytest.raises(
                    cli.JobSettlementError, match="schema owner database role"
                ):
                    await settlement_cli(command, uuid4(), *options)
                await transaction.rollback()
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_idempotency_digest_scope_and_atomic_budget(migrated_database):
    async def exercise():
        async with job_store(migrated_database, limit=70) as store:
            service, sessions, _, intent, other_project, other_actor, _ = store
            project, actor = intent.project_id, intent.actor_id
            first, replay = await asyncio.wait_for(
                asyncio.gather(
                    service.enqueue(intent, "one-key"),
                    service.enqueue(intent, "one-key"),
                ),
                10,
            )
            assert first == replay
            assert await accounting(sessions, project) == (70, 0, 1)
            with pytest.raises(IdempotencyConflict):
                await service.enqueue(
                    replace(intent, request_digest=sha256(b"changed").digest()),
                    "one-key",
                )
            with pytest.raises(BudgetExceeded):
                await service.enqueue(intent, "other-key")
            assert await accounting(sessions, project) == (70, 0, 1)

            # Even with an identical key and digest, the other scopes get their own handle.
            another = await service.enqueue(
                replace(intent, project_id=other_project), "one-key"
            )
            other_actor_job = await service.enqueue(
                replace(intent, actor_id=other_actor, ceiling_units=0), "one-key"
            )
            other_operation = await service.enqueue(
                replace(intent, operation="evaluation", ceiling_units=0), "one-key"
            )
            assert len({first, another, other_actor_job, other_operation}) == 4
            assert await service.get(other_project, actor, first) is None
            assert await service.get(project, other_actor, first) is None
            assert await accounting(sessions, other_project) == (70, 0, 1)

    asyncio.run(exercise())


def test_concurrent_distinct_requests_cannot_overspend(migrated_database):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, _, intent, *_ = store
            outcomes = await asyncio.wait_for(
                asyncio.gather(
                    service.enqueue(intent, "one-key"),
                    service.enqueue(intent, "other-key"),
                    return_exceptions=True,
                ),
                10,
            )
            assert sum(isinstance(outcome, BudgetExceeded) for outcome in outcomes) == 1
            winner = next(
                key
                for key, outcome in zip(("one-key", "other-key"), outcomes)
                if not isinstance(outcome, BaseException)
            )
            assert await service.enqueue(intent, winner) in outcomes
            assert await accounting(sessions, intent.project_id) == (70, 0, 1)

    asyncio.run(exercise())


def test_workers_skip_locked_claim_and_fence_expired_lease(migrated_database):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, clock, intent, other_project, *_ = store
            project = intent.project_id
            job_id = await service.enqueue(intent, "claim")
            assert await service.claim(other_project, operation="replay") is None
            acquired, release = asyncio.Event(), asyncio.Event()

            async def pause_under_lock(db, request):
                acquired.set()
                await release.wait()
                return True

            paused_worker = JobService(
                sessions,
                authorize=pause_under_lock,
                clock=clock,
                lease_duration=LEASE_DURATION,
            )
            first_claim = asyncio.create_task(
                paused_worker.claim(project, operation="replay")
            )
            try:
                await asyncio.wait_for(acquired.wait(), 10)
                assert (
                    await asyncio.wait_for(
                        service.claim(project, operation="replay"), 5
                    )
                    is None
                )
            finally:
                release.set()
                first, claimed_intent = await asyncio.wait_for(first_claim, 10)
            assert first.job_id == job_id and claimed_intent == intent
            assert await service.claim(project, operation="replay") is None

            clock.expire_lease()
            assert not await service.complete(first, actual_units=0, succeeded=False)
            second, _ = await service.claim(project, operation="replay")
            assert second.job_id == first.job_id and second.version == first.version + 1
            assert not await service.begin_dispatch(first)
            assert not await service.complete(first, actual_units=0, succeeded=False)
            assert await accounting(sessions, project) == (70, 0, 1)
            assert await service.begin_dispatch(second)
            result_id = uuid4()
            assert await service.complete(second, actual_units=41, result_id=result_id)
            assert not await service.complete(second, actual_units=41)
            assert await accounting(sessions, project) == (0, 41, 1)
            snapshot = await service.get(project, intent.actor_id, job_id)
            assert (snapshot.state, snapshot.actual_units, snapshot.result_id) == (
                "succeeded",
                41,
                result_id,
            )

    asyncio.run(exercise())


def test_worker_lost_after_dispatch_holds_reservation_until_reconciled(
    migrated_database,
):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, clock, intent, other_project, *_ = store
            project = intent.project_id
            job_id = await service.enqueue(intent, "charge")
            lease, _ = await service.claim(project, operation="replay")
            sent = asyncio.Event()
            billed = []

            async def charge_once():
                if await service.begin_dispatch(lease):
                    billed.append(job_id)
                    sent.set()
                    await asyncio.Future()

            consumer = asyncio.create_task(charge_once())
            try:
                await asyncio.wait_for(sent.wait(), 10)
                # Reusing the same lease cannot dispatch a second time.
                await asyncio.wait_for(charge_once(), 5)
            finally:
                consumer.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await consumer

            clock.expire_lease()
            assert not await service.complete(lease, actual_units=25)
            assert await service.claim(project, operation="replay") is None
            snapshot = await service.get(project, intent.actor_id, job_id)
            assert snapshot.state == "uncertain" and snapshot.actual_units is None
            assert await service.enqueue(intent, "charge") == job_id
            assert await service.claim(project, operation="replay") is None
            assert not await service.begin_dispatch(lease)
            with pytest.raises(BudgetExceeded):
                await service.enqueue(intent, "attempt-over-held-budget")
            assert billed == [job_id]
            assert await accounting(sessions, project) == (70, 0, 1)

            assert not await service.reconcile(
                other_project, job_id, lease.version, actual_units=25, succeeded=True
            )
            assert not await service.reconcile(
                project, job_id, lease.version + 1, actual_units=25, succeeded=True
            )
            assert await service.reconcile(
                project, job_id, lease.version, actual_units=25, succeeded=True
            )
            assert not await service.reconcile(
                project, job_id, lease.version, actual_units=25, succeeded=True
            )
            assert await accounting(sessions, project) == (0, 25, 1)
            assert await service.enqueue(intent, "charge") == job_id
            assert await service.claim(project, operation="replay") is None
            assert billed == [job_id]

    asyncio.run(exercise())


@pytest.mark.parametrize("revocation", ["grant", "membership"])
def test_revocation_before_dispatch_releases_budget(migrated_database, revocation):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, _, intent, _, _, granted = store
            job_id = await service.enqueue(intent, "revoked")
            lease, _ = await service.claim(intent.project_id, operation="replay")
            if revocation == "grant":
                granted.clear()
            else:
                async with sessions.begin() as db:
                    membership = await db.get(
                        Membership, (intent.actor_id, intent.project_id)
                    )
                    await db.delete(membership)

            assert not await service.begin_dispatch(lease)
            snapshot = await service.get(intent.project_id, intent.actor_id, job_id)
            assert snapshot.state == "cancelled"
            assert await accounting(sessions, intent.project_id) == (0, 0, 1)
            with pytest.raises(JobForbidden):
                await service.enqueue(intent, "new-key")

    asyncio.run(exercise())


def test_membership_revoked_during_grant_lookup_blocks_dispatch(migrated_database):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, clock, intent, *_ = store
            job_id = await service.enqueue(intent, "concurrent-revocation")
            lease, _ = await service.claim(intent.project_id, operation="replay")
            lookup, release = asyncio.Event(), asyncio.Event()

            async def lookup_grant(db, request):
                lookup.set()
                await release.wait()
                return True

            worker = JobService(sessions, authorize=lookup_grant, clock=clock)
            dispatch = asyncio.create_task(worker.begin_dispatch(lease))
            try:
                await asyncio.wait_for(lookup.wait(), 10)
                async with sessions.begin() as db:
                    await db.execute(
                        sa.delete(Membership).where(
                            Membership.project_id == intent.project_id,
                            Membership.principal_id == intent.actor_id,
                        )
                    )
            finally:
                release.set()
                permitted = await asyncio.wait_for(dispatch, 10)
            assert not permitted
            snapshot = await service.get(intent.project_id, intent.actor_id, job_id)
            assert snapshot.state == "cancelled" and snapshot.dispatched_at is None
            assert await accounting(sessions, intent.project_id) == (0, 0, 1)

    asyncio.run(exercise())


def test_ambiguous_failure_can_be_marked_before_expiry(migrated_database):
    async def exercise():
        async with job_store(migrated_database) as store:
            service, sessions, _, intent, *_ = store
            project = intent.project_id
            job_id = await service.enqueue(intent, "ambiguous")
            lease, _ = await service.claim(project, operation="replay")
            assert await service.begin_dispatch(lease)
            with pytest.raises(BudgetExceeded):
                await service.complete(lease, actual_units=71)
            assert await service.mark_uncertain(lease)
            assert not await service.complete(lease, actual_units=25)
            assert await service.claim(project, operation="replay") is None
            assert await accounting(sessions, project) == (70, 0, 1)
            assert await service.reconcile(
                project, job_id, lease.version, actual_units=0, succeeded=False
            )
            assert await accounting(sessions, project) == (0, 0, 1)

    asyncio.run(exercise())
