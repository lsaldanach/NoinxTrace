"""Scheduling checks that use events and never contact a provider."""

import asyncio
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.db.errors import DatabaseUnavailable
from app.evaluation import compare
from app.evaluation import runner as runner_module
from app.evaluation.runner import EvalRunner


@pytest.mark.parametrize(
    ("error", "should_settle"),
    [(DatabaseUnavailable(), False), (RuntimeError(), True)],
    ids=["database-unavailable", "scoring-defect"],
)
def test_run_next_settles_only_the_scoring_defect(monkeypatch, error, should_settle):
    async def exercise():
        project_id, actor_id, run_id = uuid4(), uuid4(), uuid4()
        lease = SimpleNamespace(version=1)
        intent = SimpleNamespace(actor_id=actor_id, grant_id=run_id)
        runner = EvalRunner(None)
        execute = AsyncMock(side_effect=error)
        complete = AsyncMock(return_value=True)
        monkeypatch.setattr(
            runner.jobs, "claim", AsyncMock(return_value=(lease, intent))
        )
        monkeypatch.setattr(runner, "_execute", execute)
        monkeypatch.setattr(runner.jobs, "complete", complete)

        try:
            assert await runner.run_next(project_id) == run_id
            execute.assert_awaited_once_with(lease, actor_id, run_id)
            if should_settle:
                complete.assert_awaited_once_with(
                    lease, actual_units=0, succeeded=False
                )
            else:
                complete.assert_not_awaited()
        finally:
            await runner.aclose()

    asyncio.run(exercise())


def test_wake_is_retained_while_running_and_at_capacity(monkeypatch):
    monkeypatch.setattr(runner_module, "MAX_DRAINERS", 1)

    async def exercise():
        first, second = uuid4(), uuid4()
        started, release, served = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []
        runner = EvalRunner(None)

        async def drain(project):
            calls.append(project)
            if len(calls) == 1:
                started.set()
                await release.wait()
            if project == second:
                served.set()
            return []

        monkeypatch.setattr(runner, "drain", drain)
        try:
            runner.wake(first)
            await asyncio.wait_for(started.wait(), 5)
            runner.wake(first)
            runner.wake(first)
            runner.wake(second)
            assert calls == [first]
            release.set()
            await asyncio.wait_for(served.wait(), 5)
            assert calls == [first, first, second]
        finally:
            await runner.aclose()

    asyncio.run(exercise())


def test_full_batch_schedules_another_pass_until_idle(monkeypatch):
    async def exercise():
        project = uuid4()
        idle = asyncio.Event()
        remaining = [uuid4() for _ in range(runner_module.DRAIN_LIMIT + 1)]
        handled = []
        runner = EvalRunner(None)

        async def run_next(project_id):
            assert project_id == project
            if not remaining:
                idle.set()
                return None
            item = remaining.pop()
            handled.append(item)
            return item

        monkeypatch.setattr(runner, "run_next", run_next)
        try:
            runner.wake(project)
            await asyncio.wait_for(idle.wait(), 5)
            assert len(handled) == runner_module.DRAIN_LIMIT + 1
        finally:
            await runner.aclose()

    asyncio.run(exercise())


def test_scoring_allowance_starts_when_a_thread_takes_the_run(monkeypatch):
    """A run that queued behind others for longer than its allowance is scored."""
    clock = SimpleNamespace(now=1000.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setattr(runner_module, "time", fake_time)
    monkeypatch.setattr(compare, "time", fake_time)

    async def exercise():
        release, submitted = threading.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        class BusyPool(ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                future = super().submit(*args, **kwargs)
                loop.call_soon_threadsafe(submitted.set)
                return future

        pool = BusyPool(max_workers=1)
        pool.submit(release.wait)
        await submitted.wait()
        submitted.clear()
        runner = EvalRunner(None, executor=pool)
        run = SimpleNamespace(
            evaluators=[{"version": 1, "kind": "exact_match"}],
            case_count=1,
            min_pass_bp=10000,
            max_regressions=0,
        )
        plan = runner_module.Plan(
            run, [compare.Case(1, None, "a")], {1: "a"}, None, frozenset()
        )
        complete = AsyncMock(return_value=True)
        monkeypatch.setattr(runner, "_load", AsyncMock(return_value=plan))
        monkeypatch.setattr(runner.jobs, "complete", complete)
        try:
            lease = SimpleNamespace(project_id=uuid4())
            scoring = asyncio.create_task(runner._execute(lease, uuid4(), uuid4()))
            await asyncio.wait_for(submitted.wait(), 5)
            clock.now += runner_module.CPU_SECONDS + 1
            release.set()
            await asyncio.wait_for(scoring, 5)
            assert complete.await_count == 1
        finally:
            release.set()
            await runner.aclose()
            pool.shutdown()

    asyncio.run(exercise())


def test_waiting_for_a_thread_and_scoring_fit_in_one_lease():
    # Each drainer holds one run, so at most this many wait for a thread.
    rounds = math.ceil(runner_module.MAX_DRAINERS / runner_module.SCORING_THREADS)
    assert rounds * runner_module.CPU_SECONDS < runner_module.LEASE_SECONDS


def test_a_scan_page_that_never_answers_does_not_stop_recovery(monkeypatch):
    async def exercise():
        answered = asyncio.Event()
        pages = []

        async def page(sessions, after):
            pages.append(after)
            if len(pages) == 1:
                await asyncio.Event().wait()  # a network that stays silent
            answered.set()
            return []

        monkeypatch.setattr(runner_module, "runnable_projects", page)
        runner = EvalRunner(None, recovery_seconds=0.01, scan_seconds=0.01)
        try:
            runner.start_recovery()
            await asyncio.wait_for(answered.wait(), 5)
        finally:
            await runner.aclose()

    asyncio.run(exercise())


@pytest.mark.parametrize("swallows_cancellation", [False, True])
def test_closing_during_a_scan_ends_the_loop(monkeypatch, swallows_cancellation):
    async def exercise():
        started = asyncio.Event()
        pages = []

        async def page(sessions, after):
            pages.append(after)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Some drivers answer a cancellation with their own error.
                if swallows_cancellation:
                    raise ConnectionError from None
                raise

        monkeypatch.setattr(runner_module, "runnable_projects", page)
        runner = EvalRunner(None, recovery_seconds=0.01)
        runner.start_recovery()
        await started.wait()
        scanner = runner._recovery
        closing = asyncio.create_task(runner.aclose())
        done, _ = await asyncio.wait({closing}, timeout=5)
        stuck = not done
        if stuck:  # let the loop end so the test can report
            monkeypatch.setattr(runner, "_recovery_seconds", 3600)
            while not closing.done():
                scanner.cancel()
                await asyncio.sleep(0.05)
        assert not stuck
        assert scanner.done() and len(pages) == 1

    asyncio.run(exercise())
