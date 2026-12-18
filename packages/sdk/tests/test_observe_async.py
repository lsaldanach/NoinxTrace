import asyncio
import sys

import pytest

from noinxtrace import context, init, observe


def test_async_success_preserves_result_and_scope():
    sink = init()
    marker = object()

    @observe()
    async def operation(value):
        await asyncio.sleep(0)
        return value

    async def run():
        prior = context._current_scope.get()
        assert await operation(marker) is marker
        assert context._current_scope.get() is prior

    asyncio.run(run())
    (span,) = sink.spans
    assert span["status"] == "success"
    assert span["parent_span_id"] is None


@pytest.mark.parametrize("during_finally", [False, True])
def test_nested_cancellation_preserves_exception_and_restores_each_scope(
    during_finally,
):
    sink = init()

    async def run():
        entered = asyncio.Event()
        never = asyncio.Event()
        observed_errors = []
        cancellation_message = "synthetic cancellation"

        async def pause():
            entered.set()
            try:
                await never.wait()
            except asyncio.CancelledError as error:
                observed_errors.append(error)
                raise

        @observe("inner")
        async def inner():
            if during_finally:
                try:
                    return
                finally:
                    await pause()
            await pause()

        @observe("outer")
        async def outer():
            active = context._current_scope.get()
            try:
                await inner()
            except asyncio.CancelledError as error:
                assert context._current_scope.get() is active
                assert error is observed_errors[0]
                raise

        @observe("canceller")
        async def cancel():
            active = context._current_scope.get()

            async def run_observed():
                assert context._current_scope.get() is active
                try:
                    await outer()
                except asyncio.CancelledError as error:
                    assert error is observed_errors[0]
                    raise
                finally:
                    assert context._current_scope.get() is active

            task = asyncio.create_task(run_observed())
            await asyncio.wait_for(entered.wait(), timeout=10)
            task.cancel(cancellation_message)
            with pytest.raises(asyncio.CancelledError) as raised:
                await task
            # Python 3.10 can recreate the error when awaiting a cancelled task.
            if sys.version_info >= (3, 11):
                assert raised.value is observed_errors[0]
                assert str(raised.value) == cancellation_message
            assert task.cancelled()
            assert context._current_scope.get() is active

        prior = context._current_scope.get()
        await cancel()
        assert context._current_scope.get() is prior

    asyncio.run(run())
    inner_span, outer_span, canceller = sink.spans
    assert [span["name"] for span in sink.spans] == ["inner", "outer", "canceller"]
    for span in (inner_span, outer_span):
        assert span["status"] == "cancelled"
        assert span["error"] == {"class": "CancelledError"}
    assert canceller["status"] == "success"
    assert inner_span["parent_span_id"] == outer_span["span_id"]
    assert outer_span["parent_span_id"] == canceller["span_id"]


def test_asyncio_to_thread_inherits_the_current_scope():
    sink = init()

    @observe()
    def child():
        pass

    @observe()
    async def parent():
        active = context._current_scope.get()
        await asyncio.to_thread(child)
        assert context._current_scope.get() is active

    asyncio.run(parent())
    child_span, parent_span = sink.spans
    assert child_span["parent_span_id"] == parent_span["span_id"]
    assert child_span["trace_id"] == parent_span["trace_id"]


def test_50_interleaved_tasks_keep_three_levels_of_parentage_per_trace():
    sink = init()

    @observe()
    async def leaf():
        await asyncio.sleep(0)

    @observe()
    async def middle():
        await asyncio.sleep(0)
        await leaf()

    @observe()
    async def root():
        await asyncio.sleep(0)
        await middle()

    async def run():
        prior = context._current_scope.get()
        await asyncio.gather(*(root() for _ in range(50)))
        assert context._current_scope.get() is prior

    asyncio.run(run())
    spans = {span["span_id"]: span for span in sink.spans}
    assert len(spans) == len(sink.spans) == 150
    traces = {}
    for span in spans.values():
        traces.setdefault(span["trace_id"], []).append(span)
    assert len(traces) == 50
    for trace in traces.values():
        assert len(trace) == 3
        by_name = {span["name"]: span for span in trace}
        assert by_name["root"]["parent_span_id"] is None
        assert by_name["middle"]["parent_span_id"] == by_name["root"]["span_id"]
        assert by_name["leaf"]["parent_span_id"] == by_name["middle"]["span_id"]
