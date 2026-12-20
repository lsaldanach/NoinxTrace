"""Project stored telemetry onto the fields permitted on the read surface."""

import re

from sqlalchemy.engine import Row

from app.db.models import Trace
from app.read.cursors import utc_text

_ERROR_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}")
_EVENT_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,128}")


def trace_summary(trace: Trace) -> dict:
    return {
        "trace_id": str(trace.trace_id),
        "started_at": utc_text(trace.started_at),
        "updated_at": utc_text(trace.updated_at),
        "span_count": trace.span_count,
        "error_count": trace.error_count,
        "input_tokens": trace.input_tokens,
        "output_tokens": trace.output_tokens,
    }


def _capture(state: str | None) -> dict | None:
    return {"state": state} if state is not None else None


def _events(value: list | None, duration_ns: int) -> list[dict] | None:
    if value is None:
        return None
    events = []
    for item in value[:32]:
        if not isinstance(item, dict):
            continue
        name, offset = item.get("name"), item.get("offset_ns")
        if (
            isinstance(name, str)
            and _EVENT_NAME.fullmatch(name)
            and type(offset) is int
            and 0 <= offset <= duration_ns
        ):
            events.append({"name": name, "offset_ns": offset})
    return events


def _error(error_class: str | None, code: str | None) -> dict | None:
    fields = {
        key: value
        for key, value in (("class", error_class), ("code", code))
        if value is not None and _ERROR_ID.fullmatch(value)
    }
    return fields or None


def span_summary(span: Row) -> dict:
    return {
        "span_id": str(span.span_id),
        "parent_span_id": str(span.parent_span_id) if span.parent_span_id else None,
        "parent_missing": span.parent_missing,
        "name": span.name,
        "kind": span.kind,
        "status": span.status,
        "started_at": utc_text(span.started_at),
        "duration_ns": span.duration_ns,
        "provider": span.provider,
        "model": span.model,
        "input_tokens": span.input_tokens,
        "output_tokens": span.output_tokens,
        "events": _events(span.events, span.duration_ns),
        "input": _capture(span.input_state),
        "output": _capture(span.output_state),
        "error": _error(span.error_class, span.error_code),
        "capture_policy_version": span.capture_policy_version,
    }
