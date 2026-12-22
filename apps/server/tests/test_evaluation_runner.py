"""Scheduling checks that use events and never contact a provider."""

import asyncio
from uuid import uuid4

from app.evaluation import runner as runner_module
from app.evaluation.runner import EvalRunner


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
