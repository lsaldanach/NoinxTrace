import json
import os
import runpy
from itertools import pairwise
from pathlib import Path
from traceback import walk_tb
from uuid import uuid4

import pytest

from noinxtrace import bind_context, context, init, log_event, observe
from noinxtrace.sink import InMemorySink


def test_sync_success_preserves_result_and_scope():
    sink = init()
    marker = object()
    prior = context._current_scope.get()

    @observe()
    def operation(value):
        assert context._current_scope.get() is not prior
        return value

    assert operation(marker) is marker
    assert context._current_scope.get() is prior
    (span,) = sink.spans
    assert span["name"] == "operation"
    assert span["kind"] == "custom"
    assert span["status"] == "success"
    assert span["parent_span_id"] is None


def test_original_error_and_user_traceback_survive_without_stringification():
    sink = init()
    prior = context._current_scope.get()
    conversions = []

    class SyntheticError(Exception):
        def __str__(self):
            conversions.append("str")
            raise RuntimeError

        def __repr__(self):
            conversions.append("repr")
            raise RuntimeError

    error = SyntheticError({"Pro-Ject_id": "synthetic"})

    @observe()
    def operation():
        raise error

    with pytest.raises(SyntheticError) as raised:
        operation()

    assert raised.value is error
    assert any(
        frame.f_code is operation.__wrapped__.__code__
        for frame, _ in walk_tb(raised.value.__traceback__)
    )
    assert context._current_scope.get() is prior
    assert conversions == []
    (span,) = sink.spans
    assert span["error"] == {"class": "SyntheticError"}
    assert span["status"] == "error"
    assert {"input", "output", "attributes"}.isdisjoint(span)


@pytest.mark.parametrize("name", ["\u0394Error", "X" * 129, "Error\n"])
def test_invalid_error_class_falls_back(name):
    sink = init()
    error_type = type(name, (Exception,), {})

    @observe()
    def operation():
        raise error_type

    with pytest.raises(error_type):
        operation()

    (span,) = sink.spans
    assert span["error"] == {"class": "Exception"}


def test_sink_failure_preserves_return_and_original_base_exception():
    class SinkFailure(BaseException):
        pass

    class FailingSink:
        def emit(self, span):
            raise SinkFailure

    init(FailingSink())
    prior = context._current_scope.get()
    before = context._diagnostics["sink_failures"]
    marker = object()
    error = KeyboardInterrupt()

    @observe()
    def succeed():
        return marker

    @observe()
    def fail():
        raise error

    assert succeed() is marker
    assert context._current_scope.get() is prior
    with pytest.raises(KeyboardInterrupt) as raised:
        fail()
    assert raised.value is error
    assert context._current_scope.get() is prior
    assert context._diagnostics["sink_failures"] - before == 2


def test_stacked_decorators_and_recursive_error_restore_each_scope():
    sink = init()
    prior = context._current_scope.get()
    error = ValueError()

    @observe()
    def recurse(depth):
        active = context._current_scope.get()
        try:
            if depth == 0:
                raise error
            recurse(depth - 1)
        finally:
            assert context._current_scope.get() is active

    @observe("outer")
    @observe("inner")
    def operation():
        active = context._current_scope.get()
        try:
            recurse(49)
        finally:
            assert context._current_scope.get() is active

    with pytest.raises(ValueError) as raised:
        operation()
    assert raised.value is error
    assert context._current_scope.get() is prior
    spans = sink.spans
    assert len(spans) == 52
    assert [span["name"] for span in spans] == ["recurse"] * 50 + ["inner", "outer"]
    assert all(span["status"] == "error" for span in spans)
    assert len({span["span_id"] for span in spans}) == 52
    assert len({span["trace_id"] for span in spans}) == 1
    assert spans[-1]["parent_span_id"] is None
    for child, parent in pairwise(spans):
        assert child["parent_span_id"] == parent["span_id"]
        assert child["duration_ns"] <= parent["duration_ns"]


def test_events_and_span_conform_to_v1_contract():
    sink = init()
    before = context._diagnostics["dropped_events"]
    log_event("outside")

    @observe("\x00" * 128, kind="tool")
    def root():
        child()
        for _ in range(33):
            log_event("\x00" + "\U0001f535" * 200)

    @observe("a\x7f\x9f\ud800b")
    def child():
        log_event("")

    root()
    child_span, root_span = sink.spans
    assert root_span["name"] == "observe"
    assert root_span["kind"] == "tool"
    assert child_span["name"] == "ab"
    assert child_span["events"][0]["name"] == "event"
    assert len(root_span["events"]) == 32
    assert all(event["name"] == "\U0001f535" * 127 for event in root_span["events"])
    assert root_span["capture_policy_version"] == 1
    assert context._diagnostics["dropped_events"] - before == 2
    for span in sink.spans:
        assert {"input", "output", "attributes"}.isdisjoint(span)
        assert all(set(event) == {"name", "offset_ns"} for event in span["events"])
    batch = {"schema_version": 1, "batch_id": str(uuid4()), "spans": sink.spans}
    verifier = Path(__file__).resolve().parents[3] / "docs" / "contracts" / "verify.py"
    assert (
        runpy.run_path(str(verifier))["validate_batch"](
            json.dumps(batch).encode("utf-8")
        )
        == batch
    )


@pytest.mark.parametrize("elapsed", [0, 86_400_000_000_002])
def test_duration_and_event_offsets_clamp(monkeypatch, elapsed):
    sink = init()
    clock = iter([1, elapsed, elapsed])
    monkeypatch.setattr(context, "monotonic_ns", lambda: next(clock))

    @observe()
    def operation():
        log_event("step")

    operation()
    (span,) = sink.spans
    expected = min(max(elapsed - 1, 0), 86_400_000_000_000)
    assert span["duration_ns"] == expected
    assert span["events"] == [{"name": "step", "offset_ns": expected}]


def test_log_event_in_copied_context_after_parent_completion_is_dropped():
    sink = init()
    before = context._diagnostics["dropped_events"]

    @observe()
    def operation():
        return bind_context(log_event)

    late_event = operation()
    late_event("late")
    (span,) = sink.spans
    assert "events" not in span
    assert context._diagnostics["dropped_events"] - before == 1


def test_replacement_keeps_in_flight_trace_on_original_sink():
    original = init(InMemorySink(capacity=2))
    replacement = InMemorySink()

    @observe()
    def root():
        init(replacement)
        child()

    @observe()
    def child():
        pass

    child()
    root()
    child()
    assert [span["name"] for span in original.spans] == ["child", "root"]
    original_child, original_root = original.spans
    assert original_child["parent_span_id"] == original_root["span_id"]
    (new_root,) = replacement.spans
    assert new_root["parent_span_id"] is None


def test_generators_are_rejected_at_decoration_time():
    def sync_generator():
        yield None

    async def async_generator():
        yield None

    for fn in (sync_generator, async_generator):
        with pytest.raises(TypeError, match="generator functions"):
            observe()(fn)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_state_lock_is_recreated_in_a_forked_child():
    assert context._state_lock.acquire(timeout=5)
    try:
        pid = os.fork()
        if pid == 0:
            acquired = False
            try:
                acquired = context._state_lock.acquire(blocking=False)
            finally:
                os._exit(0 if acquired else 1)
        _, status = os.waitpid(pid, 0)
    finally:
        context._state_lock.release()
    assert status == 0
