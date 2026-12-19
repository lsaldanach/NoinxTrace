"""Build completed v1 spans before handing them to an in-memory sink."""

import re
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice

from .capture import (
    MAX_SPAN_TEXT_BYTES,
    CaptureDiagnostics,
    CapturePolicy,
    _Sanitizer,
    _text_size,
)
from .diagnostics import _record_capture_loss

_UNSET = object()
_DEFAULT_POLICY = CapturePolicy()
_MAX_DURATION_NS = 86_400_000_000_000
_MAX_TOKENS = 2_147_483_647
_MAX_EVENTS = 32
_ENVELOPE_TEXT_BYTES = len("outputstatetruncatedvalue")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_START = re.compile(
    r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ERROR_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")


@dataclass(frozen=True)
class SpanEvent:
    """Event metadata with an optional raw attribute object for the builder."""

    name: str
    offset_ns: int
    attributes: object = field(default=None, repr=False)


def _validate_text(value: object, name: str, limit: int, pattern=None) -> None:
    if (
        type(value) is not str
        or not 1 <= len(value) <= limit
        or (pattern is not None and not pattern.fullmatch(value))
        or _CONTROL.search(value)
        or _text_size(value) is None
    ):
        raise ValueError(f"invalid {name}")


def _validate_integer(value: object, name: str, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid {name}")


def _metadata_text_size(value: object) -> int:
    # Only called on validated metadata constructed by this module.
    if type(value) is dict:
        return sum(len(key) + _metadata_text_size(item) for key, item in value.items())
    if type(value) is list:
        return sum(_metadata_text_size(item) for item in value)
    if type(value) is str:
        return len(value.encode("utf-8"))
    return 0


def build_span(
    *,
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    name: str,
    kind: str,
    status: str,
    started_at: str,
    duration_ns: int,
    diagnostics: CaptureDiagnostics,
    policy: CapturePolicy = _DEFAULT_POLICY,
    provider: str | None = None,
    model: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    error_class: str | None = None,
    error_code: str | None = None,
    events: list[SpanEvent] | tuple[SpanEvent, ...] = (),
    attributes: object = None,
    input: object = _UNSET,
    output: object = _UNSET,
) -> dict:
    """Return a fresh span dict or raise a field-only error for invalid metadata.

    Labels and error identifiers are supplied by the instrumentation. Pass only
    approved metadata there. Put user content in the capture fields instead.
    """
    if type(policy) is not CapturePolicy or type(diagnostics) is not CaptureDiagnostics:
        raise ValueError("invalid capture configuration")
    _validate_text(trace_id, "trace_id", 36, _UUID)
    _validate_text(span_id, "span_id", 36, _UUID)
    if parent_span_id is not None:
        _validate_text(parent_span_id, "parent_span_id", 36, _UUID)
        if parent_span_id == span_id:
            raise ValueError("invalid parent_span_id")
    _validate_text(name, "name", 128)
    if type(kind) is not str or kind not in (
        "agent",
        "model",
        "tool",
        "retrieval",
        "custom",
    ):
        raise ValueError("invalid kind")
    if type(status) is not str or status not in ("success", "error", "cancelled"):
        raise ValueError("invalid status")
    _validate_text(started_at, "started_at", 27, _START)
    try:
        datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%S.%f%z")
    except ValueError:
        raise ValueError("invalid started_at") from None
    _validate_integer(duration_ns, "duration_ns", 0, _MAX_DURATION_NS)
    span = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "name": name,
        "kind": kind,
        "status": status,
        "started_at": started_at,
        "duration_ns": duration_ns,
        "capture_policy_version": policy.version,
    }
    for label, value, limit in (("provider", provider, 64), ("model", model, 128)):
        if value is not None:
            _validate_text(value, label, limit)
            span[label] = value
    usage = {}
    for key, value in (
        ("input_tokens", input_tokens),
        ("output_tokens", output_tokens),
    ):
        if value is not None:
            _validate_integer(value, key, 0, _MAX_TOKENS)
            usage[key] = value
    if usage:
        span["usage"] = usage
    error = {}
    for key, value in (("class", error_class), ("code", error_code)):
        if value is not None:
            _validate_text(value, f"error {key}", 128, _ERROR_IDENTIFIER)
            error[key] = value
    if error:
        span["error"] = error

    events = _snapshot_events(events)
    event_records = _build_events(events, duration_ns)
    if event_records:
        span["events"] = event_records
    _add_capture(
        span, policy, diagnostics, attributes, events, event_records, input, output
    )
    return span


def _snapshot_events(
    events: list[SpanEvent] | tuple[SpanEvent, ...],
) -> tuple[SpanEvent, ...]:
    if (type(events) is not list and type(events) is not tuple) or len(
        events
    ) > _MAX_EVENTS:
        raise ValueError("invalid events")
    snapshot = tuple(islice(events, _MAX_EVENTS + 1))
    if len(snapshot) > _MAX_EVENTS:
        raise ValueError("invalid events")
    return snapshot


def _build_events(events: tuple[SpanEvent, ...], duration_ns: int) -> list[dict]:
    records = []
    previous = 0
    for event in events:
        if type(event) is not SpanEvent:
            raise ValueError("invalid event")
        _validate_text(event.name, "event name", 128)
        _validate_integer(event.offset_ns, "event offset_ns", previous, duration_ns)
        records.append({"name": event.name, "offset_ns": event.offset_ns})
        previous = event.offset_ns
    return records


def _add_capture(
    span: dict,
    policy: CapturePolicy,
    diagnostics: CaptureDiagnostics,
    attributes: object,
    events: tuple[SpanEvent, ...],
    event_records: list[dict],
    input: object,
    output: object,
) -> None:
    envelopes = {}
    if policy.capture_input and input is not _UNSET:
        envelopes["input"] = input
    if policy.capture_output and output is not _UNSET:
        envelopes["output"] = output
    if not (envelopes or policy.attribute_keys or policy.event_attribute_keys):
        return

    try:
        remaining = MAX_SPAN_TEXT_BYTES - _metadata_text_size(span)
        sanitizer = _Sanitizer(remaining - len(envelopes) * _ENVELOPE_TEXT_BYTES)
        capture = {key: sanitizer.envelope(value) for key, value in envelopes.items()}
        # Both the key and the captured attributes count against the span budget.
        _add_attributes(capture, sanitizer, attributes, policy.attribute_keys)
        if event_records and policy.event_attribute_keys:
            captured_events = []
            for event, record in zip(events, event_records, strict=True):
                copied = record.copy()
                _add_attributes(
                    copied, sanitizer, event.attributes, policy.event_attribute_keys
                )
                captured_events.append(copied)
            capture["events"] = captured_events
    except Exception:  # noqa: BLE001 - discard content on every sanitizer failure
        diagnostics._record_drop()
        _record_capture_loss("sanitizer")
        for key in envelopes:
            span[key] = {"state": "omitted"}
    else:
        span.update(capture)


def _add_attributes(
    record: dict, sanitizer: _Sanitizer, value: object, keys: tuple[str, ...]
) -> None:
    if not keys or type(value) is not dict:
        return
    size = len("attributes")
    if sanitizer._charge(size):
        clean = sanitizer.attributes(value, keys)
        if clean:
            record["attributes"] = clean
        else:
            sanitizer.text_remaining += size
