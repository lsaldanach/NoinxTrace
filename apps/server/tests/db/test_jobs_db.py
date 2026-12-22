"""Job races and recovery against disposable PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.models import Job, Membership, Principal, Project, ProjectJobBudget
from app.db.session import create_session_factory
from app.jobs.service import (
    BudgetExceeded,
    IdempotencyConflict,
    JobForbidden,
    JobIntent,
    JobService,
)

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
