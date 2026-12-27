"""Keyset paging shared by the newest-first metadata lists."""

from fastapi import Request

from app.api.http import ApiError
from app.api.v1.deps import get_context
from app.read.cursors import Cursor, Position, decode_cursor, encode_cursor
from app.read.filters import page_args

_DEFAULT_LIMIT = 50


def list_position(request: Request, scope: str) -> tuple[int, Position | None]:
    """Parse `limit` and `cursor`; reject every other or repeated parameter."""
    try:
        limit, token = page_args(
            request.query_params, listing=False, default=_DEFAULT_LIMIT
        )
        if token is None:
            return limit, None
        cursor = decode_cursor(get_context(request).peppers, scope, token)
    except ValueError:
        raise ApiError(400, "malformed_json") from None
    return limit, cursor.position


def next_cursor(request: Request, scope: str, last: Position | None) -> str | None:
    if last is None:
        return None
    return encode_cursor(get_context(request).peppers, scope, Cursor(last))
