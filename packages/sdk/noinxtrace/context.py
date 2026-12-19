"""Observation scopes and explicit thread context propagation."""

import os
import re
from asyncio import CancelledError
from collections.abc import Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from datetime import datetime, timezone
from functools import wraps
from inspect import isasyncgenfunction, iscoroutinefunction, isgeneratorfunction
from threading import Lock
from time import monotonic_ns
from typing import ParamSpec, TypeVar, cast
from unicodedata import category
from uuid import uuid4

from .diagnostics import (
    ExporterDiagnostics,
    _record_capture_loss,
    _with_capture_counts,
)
from .exporter import BatchExporter
from .sink import InMemorySink, Sink

CAPTURE_POLICY_VERSION = 1
_MAX_DURATION_NS = 86_400_000_000_000
_MAX_EVENTS = 32
_MAX_NAME_LENGTH = 128
_KINDS = ("agent", "model", "tool", "retrieval", "custom")
_ERROR_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_P = ParamSpec("_P")
_R = TypeVar("_R")

_state_lock = Lock()
_sink: Sink = InMemorySink()
_diagnostics = {"dropped_events": 0, "sink_failures": 0}


def _renew_state_lock() -> None:
    # A forked child inherits the lock as another thread left it. Replace it.
    global _state_lock
    _state_lock = Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_renew_state_lock)


def init(sink: Sink | None = None) -> Sink:
    """Select the sink for new traces and return it."""
    global _sink
    selected = InMemorySink() if sink is None else sink
    with _state_lock:
        _sink = selected
    return selected


def _current_sink() -> Sink:
    with _state_lock:
        return _sink


def _delivery_diagnostics(sink: Sink) -> ExporterDiagnostics:
    if issubclass(type(sink), BatchExporter):
        return BatchExporter.diagnostics(cast(BatchExporter, sink))
    return ExporterDiagnostics()


def _run_lifecycle(name: str, timeout: float) -> ExporterDiagnostics:
    sink = _current_sink()
    method = getattr(sink, name, None)
    if method is not None:
        method(timeout)
    return _with_capture_counts(_delivery_diagnostics(sink))


def flush(timeout: float = 5.0) -> ExporterDiagnostics:
    """Ask the current sink to deliver pending spans and return diagnostics."""
    return _run_lifecycle("flush", timeout)


def shutdown(timeout: float = 5.0) -> ExporterDiagnostics:
    """Stop the current sink after a bounded drain and return diagnostics."""
    return _run_lifecycle("shutdown", timeout)


def _increment(counter: str) -> None:
    with _state_lock:
        _diagnostics[counter] += 1


def _bounded_name(name: str, fallback: str) -> str:
    prefix = str.__getitem__(name, slice(_MAX_NAME_LENGTH))
    return (
        "".join(char for char in prefix if category(char) not in {"Cc", "Cs"})
        or fallback
    )


def _error_class(error: BaseException) -> str:
    # Read the native type name without invoking custom metaclass hooks.
    name = type.__dict__["__name__"].__get__(type(error))
    if str.__len__(name) <= _MAX_NAME_LENGTH and _ERROR_IDENTIFIER.fullmatch(name):
        return name
    return "Exception"


def _elapsed_ns(start: int) -> int:
    return min(max(monotonic_ns() - start, 0), _MAX_DURATION_NS)


class _Scope:
    def __init__(self, name: str, kind: str) -> None:
        self._start = monotonic_ns()
        self._started_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        self._name = name
        self._kind = kind
        self._events: list[dict[str, str | int]] | None = []
        self._event_lock = Lock()

        parent = _current_scope.get()
        self.span_id = str(uuid4())
        if parent is None:
            self.trace_id = str(uuid4())
            self._parent_id = None
            with _state_lock:
                self._sink = _sink
        else:
            self.trace_id = parent.trace_id
            self._parent_id = parent.span_id
            self._sink = parent._sink

    def __enter__(self) -> None:
        self._token = _current_scope.set(self)

    def __exit__(self, _exc_type, error: BaseException | None, _traceback) -> None:
        try:
            with self._event_lock:
                duration = _elapsed_ns(self._start)
                events, self._events = self._events, None
        finally:
            _current_scope.reset(self._token)
            del self._token

        status = "success"
        if error is not None:
            status = "cancelled" if issubclass(type(error), CancelledError) else "error"
        span: dict[str, object] = {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self._parent_id,
            "name": self._name,
            "kind": self._kind,
            "status": status,
            "started_at": self._started_at.removesuffix("+00:00") + "Z",
            "duration_ns": duration,
            "capture_policy_version": CAPTURE_POLICY_VERSION,
        }
        if error is not None:
            span["error"] = {"class": _error_class(error)}
        if events:
            span["events"] = events
        try:
            self._sink.emit(span)
        # Sink failures must leave the caller's outcome intact.
        except BaseException:  # noqa: BLE001
            _increment("sink_failures")

    def add_event(self, name: str) -> bool:
        with self._event_lock:
            if self._events is None or len(self._events) >= _MAX_EVENTS:
                return False
            self._events.append(
                {
                    "name": _bounded_name(name, "event"),
                    "offset_ns": _elapsed_ns(self._start),
                }
            )
            return True


_current_scope: ContextVar[_Scope | None] = ContextVar("noinxtrace_scope", default=None)


def observe(
    name: str | None = None, *, kind: str = "custom"
) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Record a span around each call of a sync or async function."""
    if kind not in _KINDS:
        raise ValueError("Invalid span kind")

    def decorate(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        if isgeneratorfunction(fn) or isasyncgenfunction(fn):
            raise TypeError("observe() does not support generator functions")
        label = _bounded_name(
            getattr(fn, "__name__", "") if name is None else name, "observe"
        )

        if iscoroutinefunction(fn):
            async_fn = cast(Callable[_P, Coroutine[object, object, object]], fn)

            @wraps(fn)
            async def async_wrapper(*args: _P.args, **kwargs: _P.kwargs):
                with _Scope(label, kind):
                    return await async_fn(*args, **kwargs)

            return cast(Callable[_P, _R], async_wrapper)

        @wraps(fn)
        def sync_wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with _Scope(label, kind):
                return fn(*args, **kwargs)

        return sync_wrapper

    return decorate


def log_event(name: str) -> None:
    """Add a named event to the current span if it has room."""
    scope = _current_scope.get()
    if scope is None:
        _increment("dropped_events")
        _record_capture_loss("no_scope")
    elif not scope.add_event(name):
        _increment("dropped_events")


def bind_context(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Capture the current context for a synchronous callable."""
    captured = copy_context()

    @wraps(fn)
    def bound(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        return captured.copy().run(fn, *args, **kwargs)

    return bound


def submit_with_context(
    executor: ThreadPoolExecutor,
    fn: Callable[_P, _R],
    /,
    *args: _P.args,
    **kwargs: _P.kwargs,
) -> Future[_R]:
    """Submit a callable with the context active at submission time."""
    return executor.submit(bind_context(fn), *args, **kwargs)
