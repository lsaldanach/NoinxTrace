import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, ContextVar
from threading import Barrier, Thread, get_ident

from noinxtrace import (
    bind_context,
    context,
    init,
    log_event,
    observe,
    submit_with_context,
)


def test_explicit_submission_inherits_parent_and_restores_worker_and_submitter():
    sink = init()
    prior = context._current_scope.get()
    marker = object()

    @observe()
    def child(*, fn):
        return fn

    @observe()
    def parent(executor):
        active = context._current_scope.get()
        future = submit_with_context(executor, child, fn=marker)
        assert future.result(timeout=10) is marker
        assert context._current_scope.get() is active
        assert executor.submit(context._current_scope.get).result(timeout=10) is prior

    with ThreadPoolExecutor(max_workers=1) as executor:
        parent(executor)

    child_span, parent_span = sink.spans
    assert child_span["parent_span_id"] == parent_span["span_id"]
    assert child_span["trace_id"] == parent_span["trace_id"]
    assert parent_span["parent_span_id"] is None
    assert context._current_scope.get() is prior


def test_raw_thread_starts_a_root_without_context_inheritance():
    sink = init()

    @observe()
    def child():
        pass

    @observe()
    def parent():
        # Python 3.14+ can enable native thread inheritance. Use an empty
        # context on those builds to test the boundary without inheritance.
        options = (
            {"context": Context()}
            if getattr(sys.flags, "thread_inherit_context", False)
            else {}
        )
        worker = Thread(target=child, **options)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()

    parent()
    child_span, parent_span = sink.spans
    assert child_span["parent_span_id"] is None
    assert parent_span["parent_span_id"] is None
    assert child_span["trace_id"] != parent_span["trace_id"]


def test_one_bound_callable_runs_in_eight_independent_context_copies():
    sink = init()
    barrier = Barrier(8, timeout=10)
    variable = ContextVar("synthetic_label", default="unbound")
    before = context._diagnostics["dropped_events"]

    @observe()
    def child(index):
        assert variable.get() == "captured"
        variable.set(index)
        barrier.wait()
        return variable.get()

    def run_child(index):
        barrier.wait()
        for _ in range(5):
            log_event("worker event")
        return child(index)

    @observe()
    def parent():
        token = variable.set("captured")
        try:
            bound = bind_context(run_child)
        finally:
            variable.reset(token)
        with ThreadPoolExecutor(max_workers=8) as executor:
            jobs = [executor.submit(bound, index) for index in range(8)]
            assert [job.result(timeout=10) for job in jobs] == list(range(8))
        assert variable.get() == "unbound"

    parent()
    *children, root = sink.spans
    assert len({child["span_id"] for child in children}) == len(children) == 8
    assert {child["parent_span_id"] for child in children} == {root["span_id"]}
    assert {child["trace_id"] for child in children} == {root["trace_id"]}
    assert len(root["events"]) == 32
    offsets = [event["offset_ns"] for event in root["events"]]
    assert offsets == sorted(offsets)
    assert 0 <= offsets[0] <= offsets[-1] <= root["duration_ns"]
    assert context._diagnostics["dropped_events"] - before == 8


def test_reused_worker_starts_100_roots_even_after_errors():
    sink = init()

    @observe()
    def job(index):
        if index % 4 == 0:
            raise ValueError

    def worker(index):
        assert context._current_scope.get() is None
        try:
            job(index)
        except ValueError:
            assert index % 4 == 0
        assert context._current_scope.get() is None
        return get_ident()

    with ThreadPoolExecutor(max_workers=1) as executor:
        jobs = [executor.submit(worker, index) for index in range(100)]
        assert len({job.result(timeout=10) for job in jobs}) == 1

    assert len(sink.spans) == 100
    assert len({span["trace_id"] for span in sink.spans}) == 100
    assert {span["parent_span_id"] for span in sink.spans} == {None}
    assert [span["status"] for span in sink.spans] == [
        "error",
        "success",
        "success",
        "success",
    ] * 25
