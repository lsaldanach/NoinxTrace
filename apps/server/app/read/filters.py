"""Validate bounded lookup parameters and bind them to trace cursors."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from starlette.datastructures import QueryParams

from app.read.cursors import UTC, utc_text, utc_time

MAX_QUERY_BYTES = 8192
MAX_PAGE_SIZE = 100
_DEFAULT_PAGE_SIZE = 25
_PAGE_SIZE = re.compile(r"[1-9][0-9]{0,2}")
_LABEL = re.compile(r"[^\x00-\x1f\x7f\ufffd]{1,128}")
_WINDOW = timedelta(days=31)
_EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)
_LATEST = datetime(2100, 1, 1, tzinfo=UTC)
_STATUSES = frozenset({"success", "error", "cancelled"})
_ATTRIBUTE_KEYS = frozenset({"environment", "service.name"})
_PAGE_KEYS = frozenset({"project_id", "limit", "cursor"})
_FILTER_KEYS = frozenset(
    {"started_from", "started_before", "status", "model", "attributes"}
)


@dataclass(frozen=True)
class TraceFilters:
    started_from: datetime | None
    started_before: datetime | None
    status: str | None
    model: str | None
    attributes: dict[str, str] | None

    def window(self, anchor: datetime) -> tuple[datetime, datetime]:
        if self.started_from is not None:
            end = self.started_before or min(self.started_from + _WINDOW, _LATEST)
            return self.started_from, end
        end = self.started_before or anchor
        return max(end - _WINDOW, _EARLIEST), end

    def cursor_scope(self, project_id: UUID) -> str:
        return json.dumps(
            [
                "traces",
                str(project_id),
                utc_text(self.started_from) if self.started_from is not None else None,
                utc_text(self.started_before)
                if self.started_before is not None
                else None,
                self.status,
                self.model,
                self.attributes,
            ],
            sort_keys=True,
            separators=(",", ":"),
        )


def page_args(
    query: QueryParams, *, listing: bool, default: int = _DEFAULT_PAGE_SIZE
) -> tuple[int, str | None]:
    allowed = _PAGE_KEYS | _FILTER_KEYS if listing else _PAGE_KEYS
    pairs = query.multi_items()
    if len(pairs) != len(query) or query.keys() - allowed:
        raise ValueError("invalid query parameters")
    raw_limit = query.get("limit")
    if raw_limit is None:
        return default, query.get("cursor")
    if not _PAGE_SIZE.fullmatch(raw_limit) or int(raw_limit) > MAX_PAGE_SIZE:
        raise ValueError("invalid page size")
    return int(raw_limit), query.get("cursor")


def _attribute_object(pairs: list[tuple[str, str]]) -> dict[str, str]:
    if len(pairs) != len(dict(pairs)):
        raise ValueError("duplicate attribute key")
    return dict(pairs)


def _attributes(raw: str) -> dict[str, str]:
    try:
        value = json.loads(raw, object_pairs_hook=_attribute_object)
    except RecursionError:
        raise ValueError("invalid attributes") from None
    if (
        not isinstance(value, dict)
        or not value
        or value.keys() - _ATTRIBUTE_KEYS
        or any(
            not isinstance(item, str) or not _LABEL.fullmatch(item)
            for item in value.values()
        )
    ):
        raise ValueError("invalid attributes")
    # JSON escapes can introduce isolated surrogates despite valid URL encoding.
    for item in value.values():
        item.encode("utf-8")
    return value


def trace_filters(query: QueryParams) -> TraceFilters:
    raw_start = query.get("started_from")
    raw_end = query.get("started_before")
    start = utc_time(raw_start) if raw_start is not None else None
    end = utc_time(raw_end) if raw_end is not None else None
    if start is not None and not _EARLIEST <= start < _LATEST:
        raise ValueError("invalid start time")
    if end is not None and not _EARLIEST < end <= _LATEST:
        raise ValueError("invalid end time")
    if (
        start is not None
        and end is not None
        and not timedelta(0) < end - start <= _WINDOW
    ):
        raise ValueError("invalid time window")

    status = query.get("status")
    model = query.get("model")
    if status is not None and status not in _STATUSES:
        raise ValueError("invalid status")
    if model is not None and not _LABEL.fullmatch(model):
        raise ValueError("invalid model")
    raw_attributes = query.get("attributes")
    attributes = _attributes(raw_attributes) if raw_attributes is not None else None
    return TraceFilters(start, end, status, model, attributes)
