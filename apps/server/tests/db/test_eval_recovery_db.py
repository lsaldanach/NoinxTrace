"""Runs whose wake was lost with a process or a database cut still finish.

A lost process is a new application or runner in this process, and a database
cut is an injected connection error. No test stops PostgreSQL.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID

import sqlalchemy as sa

from app.core.crypto import KeyRing
from app.db.errors import DatabaseUnavailable
from app.db.models import EvalResult, EvalSummary, Job, ProjectJobBudget
from app.encryption import encrypt_project
from app.evaluation import runner as runner_module
from app.evaluation.runner import EvalRunner
from app.jobs.service import JobIntent, JobService
from app.main import create_app
from app.recovery import quarantine_outbound
from tests.db.test_eval_runs_db import (
    body,
    count,
    dashboard,
    make_revision,
    set_role,
    status,
    submit,
    synthetic,
)


async def queue_run(env, project, key):
    dataset, revision = await make_revision(env, project, synthetic("a"))
    response = await submit(env, project, body(dataset, revision, {1: "a"}), key)
    assert response.status_code == 202, response.text
    return response.json()["eval_run_id"]


async def job_of(env, run_id):
    async with env.owner() as db:
        return await db.scalar(sa.select(Job).where(Job.grant_id == UUID(run_id)))


async def until(check):
    async with asyncio.timeout(30):
        while not await check():
            await asyncio.sleep(0.02)


async def in_state(env, run_id, state):
    async def check():
        return (await job_of(env, run_id)).state == state

    await until(check)


@asynccontextmanager
async def recovering(env, **options):
    runner = EvalRunner(env.runtime, recovery_seconds=0.05, **options)
    try:
        runner.start_recovery()
        yield runner
    finally:
        await runner.aclose()


async def lose_after_claim(env, project):
    """Claim as a worker that then disappears, and let its lease run out."""
    worker = EvalRunner(env.runtime, lease_seconds=0.2)
    try:
        assert await worker.jobs.claim(project, operation="evaluation") is not None
    finally:
        await worker.aclose()
    await asyncio.sleep(0.3)


def test_a_new_app_instance_finishes_runs_without_a_new_submission(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            # Claimed by the process that stopped, then never claimed at all.
            claimed = await queue_run(env, home, "restart-0001")
            await lose_after_claim(env, home)
            queued = await queue_run(env, home, "restart-0002")
            # Lost on every attempt it was allowed.
            spent = await queue_run(env, other, "restart-0003")
            for _ in range(runner_module.MAX_ATTEMPTS):
                await lose_after_claim(env, other)
            ring = KeyRing("test", {"test": bytes(range(32))})
            assert (await encrypt_project(env.owner, ring, home))[1] is True

            app = create_app(
                settings=auth_settings(),
                peppers=peppers,
                session_factory=env.runtime,
                evaluation_autostart=True,
            )
            async with app.router.lifespan_context(app):
                await in_state(env, claimed, "succeeded")
                await in_state(env, queued, "succeeded")
                await in_state(env, spent, "failed")

            assert (await job_of(env, claimed)).lease_version == 2
            assert (await job_of(env, queued)).lease_version == 1
            done = (await status(env, home, claimed)).json()
            assert done["outcome"] == "passed"
            ended = (await status(env, other, spent)).json()
            assert ended["state"] == "error"
            assert ended["outcome"] == "infrastructure_error"

    asyncio.run(exercise())


def test_a_run_dropped_by_a_simulated_database_cut_is_recovered(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            run = await queue_run(env, home, "cut-00000001")
            runner = EvalRunner(env.runtime, lease_seconds=1, recovery_seconds=0.05)
            execute, complete = runner._execute, runner.jobs.complete
            cut = asyncio.Event()

            async def database_gone(*args, **kwargs):
                cut.set()
                raise ConnectionRefusedError

            try:
                # The cut hits after the claim: scoring and settling both fail.
                monkeypatch.setattr(runner, "_execute", database_gone)
                monkeypatch.setattr(runner.jobs, "complete", database_gone)
                runner.wake(home)
                await cut.wait()
                await asyncio.gather(*runner._drainers.values())
                assert (await status(env, home, run)).json()["state"] == "running"
                monkeypatch.setattr(runner, "_execute", execute)
                monkeypatch.setattr(runner.jobs, "complete", complete)

                # The first scan still finds the database away.
                scan, failures = runner_module.runnable_projects, []

                async def away_once(sessions, after):
                    if not failures:
                        failures.append(True)
                        raise ConnectionRefusedError
                    return await scan(sessions, after)

                monkeypatch.setattr(runner_module, "runnable_projects", away_once)
                runner.start_recovery()
                await in_state(env, run, "succeeded")
                assert failures
            finally:
                await runner.aclose()
            assert (await job_of(env, run)).lease_version == 2

    asyncio.run(exercise())


def test_database_back_before_failure_settlement_still_retries(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            run = await queue_run(env, home, "cut-00000002")
            runner = EvalRunner(env.runtime, lease_seconds=1, recovery_seconds=0.05)
            lock_search = runner_module.lock_search_project

            async def fail_once(*args, **kwargs):
                # Lose the database in the result transaction after scoring.
                monkeypatch.setattr(runner_module, "lock_search_project", lock_search)
                raise DatabaseUnavailable

            monkeypatch.setattr(runner_module, "lock_search_project", fail_once)
            try:
                assert await runner.run_next(home) == UUID(run)
                job = await job_of(env, run)
                assert (job.state, job.lease_version) == ("leased", 1)
                assert await count(env, EvalSummary) == 0
                assert await count(env, EvalResult) == 0
                runner.start_recovery()
                await in_state(env, run, "succeeded")
            finally:
                await runner.aclose()
            assert (await job_of(env, run)).lease_version == 2
            assert (await status(env, home, run)).json()["outcome"] == "passed"
            assert await count(env, EvalSummary) == 1
            assert await count(env, EvalResult) == 1

    asyncio.run(exercise())


def test_two_runners_in_one_process_run_once_and_respect_a_live_lease(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            held = await queue_run(env, home, "replica-0001")
            release, started = asyncio.Event(), asyncio.Event()
            executed = []
            execute = EvalRunner._execute

            async def counted(self, lease, actor_id, run_id):
                executed.append(run_id)
                if run_id == UUID(held):
                    started.set()
                    await release.wait()
                await execute(self, lease, actor_id, run_id)

            monkeypatch.setattr(EvalRunner, "_execute", counted)
            scan = runner_module.runnable_projects
            scans = []

            async def counted_scan(sessions, after):
                projects = await scan(sessions, after)
                scans.append(projects)
                return projects

            monkeypatch.setattr(runner_module, "runnable_projects", counted_scan)

            async def more_scans(number):
                wanted = len(scans) + number

                async def check():
                    return len(scans) >= wanted

                await until(check)

            slow = EvalRunner(env.runtime)
            try:
                slow.wake(home)
                await started.wait()
                lost = await queue_run(env, other, "replica-0002")
                await lose_after_claim(env, other)
                async with recovering(env), recovering(env):
                    await in_state(env, lost, "succeeded")
                    await more_scans(6)
                    # The slow worker's lease is live: nobody else took its run.
                    assert executed == [UUID(held), UUID(lost)]
                    assert (await job_of(env, held)).lease_version == 1
                    release.set()
                    await in_state(env, held, "succeeded")
            finally:
                release.set()
                await slow.aclose()
            assert executed == [UUID(held), UUID(lost)]
            assert await count(env, EvalSummary) == 2
            assert await count(env, EvalResult) == 2

    asyncio.run(exercise())


def test_a_slow_worker_whose_lease_expired_cannot_settle(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            run = await queue_run(env, home, "slow-0000001")
            slow = EvalRunner(env.runtime, lease_seconds=0.5)
            release, started = asyncio.Event(), asyncio.Event()
            execute, complete = slow._execute, slow.jobs.complete
            settled = []

            async def held(*args):
                started.set()
                await release.wait()
                await execute(*args)

            async def observed(*args, **kwargs):
                settled.append(await complete(*args, **kwargs))
                return settled[-1]

            monkeypatch.setattr(slow, "_execute", held)
            monkeypatch.setattr(slow.jobs, "complete", observed)
            try:
                slow.wake(home)
                await started.wait()
                async with recovering(env):
                    await in_state(env, run, "succeeded")
                release.set()
                await asyncio.gather(*slow._drainers.values())
            finally:
                release.set()
                await slow.aclose()
            assert settled == [False]
            assert (await job_of(env, run)).lease_version == 2
            assert await count(env, EvalSummary) == 1
            assert await count(env, EvalResult) == 1

    asyncio.run(exercise())


def test_recovery_stays_in_scope_and_never_touches_quarantined_work(
    migrated_database, auth_settings, peppers
):
    async def allow(db, intent):
        return True

    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            actor = env.ids["actor"]
            async with env.owner.begin() as db:
                await db.execute(sa.update(ProjectJobBudget).values(limit_units=100))
            kept = await queue_run(env, home, "scope-000001")
            revoked = await queue_run(env, other, "scope-000002")
            await set_role(env, "actor", other, "viewer")
            # A replay sent by a process that died: its outcome is unknown.
            intent = JobIntent(
                home, actor, "replay", actor, actor, bytes(32), "USD", 40
            )
            paid, _ = await JobService(env.runtime, authorize=allow).dispatch_once(
                intent, "paid-0000001", dispatch_guard=sa.true
            )

            async def money():
                async with env.owner() as db:
                    budget = await db.scalar(
                        sa.select(ProjectJobBudget).where(
                            ProjectJobBudget.project_id == home
                        )
                    )
                    job = await db.get(Job, (home, paid))
                    return budget.held_units, budget.spent_units, job.lease_version

            # A restored copy is quarantined before any runner connects to it.
            async with env.owner.begin() as db:
                assert (await quarantine_outbound(db))[0] == 1
            before = await money()
            assert before == (40, 0, 2)
            async with recovering(env):
                await in_state(env, kept, "succeeded")
                await in_state(env, revoked, "cancelled")
            assert await money() == before
            async with env.owner() as db:
                assert (await db.get(Job, (home, paid))).state == "uncertain"
            assert await count(env, EvalSummary) == 1

    asyncio.run(exercise())


def test_a_blocked_scan_is_abandoned_and_the_next_one_recovers(
    migrated_database, auth_settings, peppers, caplog
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            run = await queue_run(env, env.projects["home"], "blocked-0001")

            async def abandoned():
                return "evaluation scan failed type=TimeoutError" in caplog.messages

            async with env.owner.begin() as db:
                await db.execute(sa.text("LOCK TABLE jobs IN ACCESS EXCLUSIVE MODE"))
                runner = EvalRunner(env.runtime, recovery_seconds=0.05, scan_seconds=1)
                runner.start_recovery()
                try:
                    await until(abandoned)
                except BaseException:
                    await runner.aclose()
                    raise
            try:
                await in_state(env, run, "succeeded")
            finally:
                await runner.aclose()

    asyncio.run(exercise())


def test_recovery_leaves_expired_paid_dispatches_as_they_were(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def allow(db, intent):
        return True

    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, actor = env.projects["home"], env.ids["actor"]
            async with env.owner.begin() as db:
                await db.execute(sa.update(ProjectJobBudget).values(limit_units=100))
            run = await queue_run(env, home, "unswept-00001")
            # Sent by a process that died, in a database that was never restored.
            sender = JobService(
                env.runtime, authorize=allow, lease_duration=timedelta(seconds=0.5)
            )
            for operation in ("replay", "judge"):
                intent = JobIntent(
                    home, actor, operation, actor, actor, bytes(32), "USD", 20
                )
                await sender.dispatch_once(
                    intent, f"{operation}-000001", dispatch_guard=sa.true
                )
            await asyncio.sleep(0.6)

            async def paid_work():
                async with env.owner() as db:
                    jobs = await db.execute(
                        sa.select(
                            Job.operation,
                            Job.state,
                            Job.lease_version,
                            Job.lease_until,
                        )
                        .where(Job.operation != "evaluation")
                        .order_by(Job.operation)
                    )
                    budget = await db.execute(
                        sa.select(
                            ProjectJobBudget.held_units, ProjectJobBudget.spent_units
                        ).where(ProjectJobBudget.project_id == home)
                    )
                    return jobs.all(), budget.one()

            before = await paid_work()
            assert [tuple(job[:3]) for job in before[0]] == [
                ("judge", "dispatching", 1),
                ("replay", "dispatching", 1),
            ]
            assert tuple(before[1]) == (40, 0)

            scan, scans = runner_module.runnable_projects, []

            async def counted_scan(sessions, after):
                projects = await scan(sessions, after)
                scans.append(projects)
                return projects

            async def several_scans():
                return len(scans) >= 6

            monkeypatch.setattr(runner_module, "runnable_projects", counted_scan)
            async with recovering(env):
                await in_state(env, run, "succeeded")
                scans.clear()
                await until(several_scans)
            assert await paid_work() == before
            # Only paid work is left, and a scan does not list its project.
            assert scans[-1] == []

    asyncio.run(exercise())
