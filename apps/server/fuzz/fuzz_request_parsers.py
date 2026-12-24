"""Small parsers of request data that run before any database work."""

import json
from datetime import datetime, timedelta
from uuid import UUID

import atheris
from _run import run
from starlette.datastructures import QueryParams

with atheris.instrument_imports(include=["app"]):
    from app.core.ingest_keys import Peppers, format_key, parse_key
    from app.ingest.decode import check_representation
    from app.ingest.errors import IngestError
    from app.read.cursors import UTC, decode_cursor
    from app.read.filters import MAX_PAGE_SIZE, page_args, trace_filters
    from app.read.search import MAX_LIMIT, MAX_TERMS, parse_search

PROJECT = UUID(int=1)
NOW = datetime(2026, 1, 5, tzinfo=UTC)
# Synthetic and built at runtime. No input can carry a valid cursor tag for it.
PEPPERS = Peppers(1, {1: "".join(chr(ord("A") + index % 26) for index in range(48))})


def check_window(filters) -> None:
    start, end = filters.window(NOW)
    assert timedelta(0) < end - start <= timedelta(days=31)


def search_body(data: bytes) -> None:
    try:
        params = parse_search(data)
    except ValueError:
        return
    assert 1 <= len(params.terms) <= MAX_TERMS
    assert all(2 <= len(term) <= 64 and term.encode() for term in params.terms)
    assert params.fields and set(params.fields) <= {"input", "output"}
    assert len(params.fields) == len(set(params.fields))
    assert 1 <= params.limit <= MAX_LIMIT
    check_window(params.filters)
    params.cursor_scope(PROJECT)
    if params.cursor is not None:
        cursor(params.cursor)


def ingest_key(data: bytes) -> None:
    text = data.decode("utf-8", "surrogateescape")
    parsed = parse_key(text)
    if parsed is not None:
        assert format_key(parsed.public_id, parsed.secret) == text


def query(data: bytes) -> None:
    parameters = QueryParams(data.decode("latin-1"))
    for listing in (True, False):
        try:
            limit, _ = page_args(parameters, listing=listing)
        except ValueError:
            continue
        assert 1 <= limit <= MAX_PAGE_SIZE
    try:
        filters = trace_filters(parameters)
    except ValueError:
        return
    check_window(filters)
    filters.cursor_scope(PROJECT)


def cursor(token: str) -> None:
    try:
        decode_cursor(PEPPERS, "traces", token)
    except ValueError:
        pass


def representation(data: bytes) -> None:
    content_types, _, encodings = data.decode("latin-1").partition("\0")
    try:
        check_representation(content_types.split("\n"), encodings.split("\n"))
    except IngestError as error:
        assert (error.status, error.code) == (415, "unsupported_media_type")


PARSERS = (
    search_body,
    ingest_key,
    query,
    lambda data: cursor(data.decode("latin-1")),
    representation,
)


def test_one_input(data: bytes) -> None:
    if data:
        PARSERS[data[0] % len(PARSERS)](data[1:])


if __name__ == "__main__":
    search = {
        "terms": ["alpha beta", "gamma"],
        "fields": ["output"],
        "started_from": "2026-01-01T00:00:00Z",
        "started_before": "2026-01-02T00:00:00.000001Z",
        "limit": 5,
        "cursor": "abc",
    }
    # A well formed key, written out so that the source holds nothing like one.
    key = b"nx" + b"t_" + b"0a" * 16 + b"_" + b"1b" * 32
    seeds = [
        b"\x00" + json.dumps(search).encode(),
        b"\x01" + key,
        b"\x02started_from=2026-01-01T00:00:00Z&status=error&model=m&limit=10",
        b'\x02attributes={"environment":"test","service.name":"a"}',
        b"\x03" + b"A" * 80,
        b'\x04application/json; charset="utf-8"\x00identity',
    ]
    run(test_one_input, seeds, max_len=4_096)
