"""Validate v1 records after strict JSON decoding, with no coercion or defaults."""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ingest.errors import IngestError, invalid_batch

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_STARTED_AT = re.compile(
    r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ERROR_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}")
_DURATION_MAX = 86_400_000_000_000
# A wall clock set further ahead than this is wrong, and expiry compares it.
_MAX_AHEAD = timedelta(hours=24)
_RESERVED_PREFIXES = (
    "project",
    "tenant",
    "principal",
    "actor",
    "permission",
    "price",
    "cost",
    "budget",
    "job",
)
_SPAN_REQUIRED = {
    "trace_id",
    "span_id",
    "parent_span_id",
    "name",
    "kind",
    "status",
    "started_at",
    "duration_ns",
    "capture_policy_version",
}
_SPAN_OPTIONAL = {
    "provider",
    "model",
    "usage",
    "attributes",
    "events",
    "input",
    "output",
    "error",
}
_KINDS = ("agent", "model", "tool", "retrieval", "custom")
_STATUSES = ("success", "error", "cancelled")


@dataclass(frozen=True)
class Batch:
    batch_id: str
    spans: list[dict[str, Any]] = field(repr=False)


def _record(value, required: set[str], optional: set[str]) -> None:
    if (
        not isinstance(value, dict)
        or required - value.keys()
        or value.keys() - required - optional
    ):
        raise invalid_batch()


def _uuid(value) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _integer(value, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _label(value, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= limit
        and not _CONTROL.search(value)
    )


def _telemetry(value) -> None:
    if isinstance(value, dict):
        if len(value) > 32:
            raise invalid_batch()
        for key, item in value.items():
            normalized = key.casefold().replace("_", "").replace("-", "")
            if (
                not 1 <= len(key) <= 64
                or normalized == "isadmin"
                or normalized.startswith(_RESERVED_PREFIXES)
            ):
                raise invalid_batch()
            _telemetry(item)
    elif isinstance(value, list):
        if len(value) > 64:
            raise invalid_batch()
        for item in value:
            _telemetry(item)
    elif isinstance(value, str) and len(value) > 4096:
        raise invalid_batch()


def _attributes(value) -> None:
    if not isinstance(value, dict):
        raise invalid_batch()
    _telemetry(value)


def _capture(value) -> None:
    _record(value, {"state"}, {"value"})
    state = value["state"]
    if state in ("captured", "truncated") and "value" in value:
        _telemetry(value["value"])
    elif state not in ("omitted", "masked") or "value" in value:
        raise invalid_batch()


def started_at(value: str) -> datetime:
    # The shape check requires a literal Z and six digits before calendar parsing.
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


def _span(span, index: int, latest: datetime) -> None:
    _record(span, _SPAN_REQUIRED, _SPAN_OPTIONAL)
    parent = span["parent_span_id"]
    if (
        not _uuid(span["trace_id"])
        or not _uuid(span["span_id"])
        or (parent is not None and not _uuid(parent))
        or not _label(span["name"], 128)
        or span["kind"] not in _KINDS
        or span["status"] not in _STATUSES
        or not _integer(span["duration_ns"], 0, _DURATION_MAX)
        or not _integer(span["capture_policy_version"], 1, 65_535)
    ):
        raise invalid_batch()
    for field_name, limit in (("provider", 64), ("model", 128)):
        if field_name in span and not _label(span[field_name], limit):
            raise invalid_batch()
    if "usage" in span:
        _record(span["usage"], set(), {"input_tokens", "output_tokens"})
        if not all(
            _integer(value, 0, 2_147_483_647) for value in span["usage"].values()
        ):
            raise invalid_batch()
    if "attributes" in span:
        _attributes(span["attributes"])
    for field_name in ("input", "output"):
        if field_name in span:
            _capture(span[field_name])
    if "error" in span:
        error = span["error"]
        _record(error, set(), {"class", "code"})
        if not error or not all(
            isinstance(value, str) and _ERROR_ID.fullmatch(value)
            for value in error.values()
        ):
            raise invalid_batch()
    path = f"/spans/{index}"
    if parent == span["span_id"]:
        raise invalid_batch(f"{path}/parent_span_id")
    stamp = span["started_at"]
    if not isinstance(stamp, str) or not _STARTED_AT.fullmatch(stamp):
        raise invalid_batch(f"{path}/started_at")
    try:
        parsed = started_at(stamp)
    except ValueError:
        raise invalid_batch(f"{path}/started_at") from None
    if parsed > latest:
        raise invalid_batch(f"{path}/started_at")
    _events(span.get("events", []), span["duration_ns"], path)


def _events(events, duration: int, path: str) -> None:
    if not isinstance(events, list) or len(events) > 32:
        raise invalid_batch()
    previous = 0
    for index, event in enumerate(events):
        _record(event, {"name", "offset_ns"}, {"attributes"})
        if not _label(event["name"], 128) or not _integer(
            event["offset_ns"], 0, _DURATION_MAX
        ):
            raise invalid_batch()
        if "attributes" in event:
            _attributes(event["attributes"])
        offset = event["offset_ns"]
        if not previous <= offset <= duration:
            raise invalid_batch(f"{path}/events/{index}/offset_ns")
        previous = offset


def validate_batch(value, *, now: datetime | None = None) -> Batch:
    """Check one batch against the v1 rules. ``now`` is the server clock."""
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int:
        raise invalid_batch("/schema_version")
    if value["schema_version"] != 1:
        raise IngestError(422, "unsupported_schema_version", "/schema_version")
    _record(value, {"schema_version", "batch_id", "spans"}, set())
    spans = value["spans"]
    if (
        not _uuid(value["batch_id"])
        or not isinstance(spans, list)
        or not 1 <= len(spans) <= 100
    ):
        raise invalid_batch()
    latest = (now or datetime.now(UTC)) + _MAX_AHEAD
    for index, span in enumerate(spans):
        _span(span, index, latest)
    return Batch(value["batch_id"], spans)
