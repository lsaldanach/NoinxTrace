"""Runs whose wake was lost with a process or a database cut still finish."""

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import sqlalchemy as sa

from app.core.crypto import KeyRing
from app.db.models import Job
from app.encryption import encrypt_project
from app.evaluation import runner as runner_module
from app.evaluation.runner import EvalRunner
from app.main import create_app
from tests.db.test_eval_runs_db import (
    body,
    dashboard,
    make_revision,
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


def test_a_restarted_api_finishes_runs_without_a_new_submission(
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


def test_a_run_dropped_by_a_database_cut_is_recovered_in_the_same_process(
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
