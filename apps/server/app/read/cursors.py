"""Authenticated keyset positions for the trace read routes."""

import base64
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from app.core.ingest_keys import Peppers

UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,256}")
_UTC_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z"
)


@dataclass(frozen=True)
class Position:
    started_at: datetime
    id: UUID


@dataclass(frozen=True)
class Cursor:
    position: Position
    window_end: datetime | None = None


def utc_time(value: str) -> datetime:
    if not _UTC_TIME.fullmatch(value):
        raise ValueError("invalid UTC timestamp")
    head, _, fraction = value[:-1].partition(".")
    return datetime.fromisoformat(f"{head}.{fraction.ljust(6, '0')}+00:00")


def utc_text(value: datetime) -> str:
    return (
        value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def _base64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _tag(peppers: Peppers, scope: str, payload: bytes) -> bytes:
    # Derive a separate key through the existing pepper API. This ID cannot be
    # issued as an ingest key ID (32 lowercase hex digits).
    key = peppers.digest(peppers.current_version, "trace-read-cursor-v1", "")
    assert key is not None
    return hmac.digest(key, scope.encode("utf-8") + b"\0" + payload, "sha256")


def encode_cursor(peppers: Peppers, scope: str, cursor: Cursor) -> str:
    payload = json.dumps(
        [
            utc_text(cursor.position.started_at),
            str(cursor.position.id),
            utc_text(cursor.window_end) if cursor.window_end is not None else None,
        ],
        separators=(",", ":"),
    ).encode("ascii")
    return _base64(_tag(peppers, scope, payload) + payload)


def decode_cursor(peppers: Peppers, scope: str, token: str) -> Cursor:
    try:
        if not _TOKEN.fullmatch(token):
            raise ValueError
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        tag, payload = raw[:32], raw[32:]
        if _base64(raw) != token or not hmac.compare_digest(
            tag, _tag(peppers, scope, payload)
        ):
            raise ValueError
        started_at, id_text, window_end = json.loads(payload)
        return Cursor(
            Position(utc_time(started_at), UUID(id_text)),
            utc_time(window_end) if window_end is not None else None,
        )
    except (ValueError, TypeError):
        raise ValueError("invalid trace cursor") from None
