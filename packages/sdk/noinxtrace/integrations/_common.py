"""Shared span lifecycle for callbacks that may finish in another task."""

from asyncio import CancelledError
from contextlib import suppress
from datetime import datetime, timezone
from functools import wraps
from time import monotonic_ns
from uuid import uuid4

from ..capture import _SECRET_TEXT, MAX_SPAN_TEXT_BYTES, CapturePolicy
from ..context import _current_scope, _current_sink, _elapsed_ns, _error_class
from ..schemas import _metadata_text_size, build_span
from ..wrappers.openai import _model_label

DEFAULT_POLICY = CapturePolicy()
MISSING = object()


def best_effort(callback):
    @wraps(callback)
    def guarded(*args, **kwargs):
        # A telemetry failure must never replace an application outcome.
        with suppress(Exception):
            return callback(*args, **kwargs)

    return guarded


def field(record, name):
    return record.get(name) if isinstance(record, dict) else getattr(record, name, None)


def label(value, *, limit=128):
    value = _model_label(value)
    return value if value is not None and len(value) <= limit else None


def usage_fields(usage, input_key, output_key):
    fields = {}
    for key, target in ((input_key, "input_tokens"), (output_key, "output_tokens")):
        count = field(usage, key)
        if type(count) is int and 0 <= count <= 2_147_483_647:
            fields[target] = count
    return fields


class PendingSpan:
    def __init__(self, name, kind, policy, diagnostics, parent=None, **metadata):
        self.started = monotonic_ns()
        self.started_at = (
            datetime.now(timezone.utc)
            .isoformat(timespec="microseconds")
            .removesuffix("+00:00")
            + "Z"
        )
        self.span_id = str(uuid4())
        if parent is not None:
            self.trace_id = parent.trace_id
            self.parent_span_id = parent.span_id
            self.sink = parent.sink
        else:
            scope = _current_scope.get()
            self.trace_id = str(uuid4()) if scope is None else scope.trace_id
            self.parent_span_id = None if scope is None else scope.span_id
            self.sink = _current_sink() if scope is None else scope._sink
        self.policy = policy
        self.diagnostics = diagnostics
        self.name = name
        self.kind = kind
        self.metadata = metadata
        self.input_envelope = None
        self.token = None

    def snapshot_input(self, value):
        # Retain only a detached, sanitized envelope until a terminal callback.
        self.input_envelope = self._build("success", 0, input=value).get("input")

    def finish(self, *, error=None, failed=False, **fields):
        status = "error" if failed or error is not None else "success"
        if issubclass(type(error), (CancelledError, GeneratorExit)):
            status = "cancelled"
        if error is not None:
            name = _error_class(error)
            fields["error_class"] = "Exception" if _SECRET_TEXT.search(name) else name
        if status != "success":
            fields.pop("output", None)
        span = self._build(status, _elapsed_ns(self.started), **fields)
        if self.input_envelope is not None:
            span["input"] = self.input_envelope
            if _metadata_text_size(span) > MAX_SPAN_TEXT_BYTES:
                if "output" in span:
                    span["output"] = {"state": "omitted"}
                if _metadata_text_size(span) > MAX_SPAN_TEXT_BYTES:
                    span["input"] = {"state": "omitted"}
        self.sink.emit(span)

    def _build(self, status, duration, **fields):
        return build_span(
            trace_id=self.trace_id,
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            name=self.name,
            kind=self.kind,
            status=status,
            started_at=self.started_at,
            duration_ns=duration,
            diagnostics=self.diagnostics,
            policy=self.policy,
            **{**self.metadata, **fields},
        )
