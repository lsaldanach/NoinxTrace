"""Bounded full-text search over the permitted text projection.

The request is a closed vocabulary: plain terms, a field list, a time window and
a page size. Every term becomes a phrase query through ``phraseto_tsquery``, so
no caller-supplied operator, prefix, regular expression or path ever reaches the
database, and terms travel only as bound parameters. Hits and snippets come only
from ``span_search_text`` rows of the authorized project, and only while that
project's opt-in flag is set.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import QueryParams

from app.db.models import Project, Span, SpanSearchText
from app.lifecycle_scope import trace_is_live
from app.read.cursors import Position, utc_text
from app.read.filters import TraceFilters, trace_filters

MAX_TERMS = 8
MIN_TERM_CHARS = 2
MAX_TERM_CHARS = 64
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
SNIPPET_CHARS = 200
_BEFORE_MATCH = 60
_TERM = re.compile(r"[^\x00-\x1f\x7f\ufffd]{2,64}")
_WORD = re.compile(r"[^\W_]+")
S = SpanSearchText


class InvalidTerm(ValueError):
    """A term has no indexable word. Carries no text, so it cannot leak the term."""


class SearchRequest(BaseModel):
    """The only accepted body. Unknown members and loose types are rejected."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    terms: Annotated[list[str], Field(min_length=1, max_length=MAX_TERMS)]
    fields: Annotated[list[Literal["input", "output"]], Field(min_length=1)] = [
        "input",
        "output",
    ]
    started_from: Annotated[str | None, Field(max_length=32)] = None
    started_before: Annotated[str | None, Field(max_length=32)] = None
    limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT
    cursor: Annotated[str | None, Field(max_length=256)] = None

    @field_validator("terms")
    @classmethod
    def _terms(cls, terms: list[str]) -> list[str]:
        for term in terms:
            if (
                not _TERM.fullmatch(term)
                or term != term.strip()
                or _WORD.search(term) is None
            ):
                raise ValueError("invalid term")
            # JSON escapes can produce isolated surrogates.
            term.encode("utf-8")
        return terms

    @field_validator("fields")
    @classmethod
    def _fields(cls, fields: list[str]) -> list[str]:
        if len(set(fields)) != len(fields):
            raise ValueError("duplicate field")
        return fields


@dataclass(frozen=True)
class SearchParams:
    terms: tuple[str, ...]
    fields: tuple[str, ...]
    filters: TraceFilters
    limit: int
    cursor: str | None

    def cursor_scope(self, project_id: UUID) -> str:
        # The scope only keys the cursor MAC. Hashing keeps terms out of any
        # value that is stored or compared elsewhere.
        canonical = json.dumps(
            [
                "search",
                str(project_id),
                self.terms,
                sorted(self.fields),
                utc_text(self.filters.started_from)
                if self.filters.started_from is not None
                else None,
                utc_text(self.filters.started_before)
                if self.filters.started_before is not None
                else None,
            ],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return "search:" + hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _unique_members(pairs: list[tuple[str, object]]) -> dict:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate member")
    return dict(pairs)


def _reject_constant(_: str):
    raise ValueError("non-JSON token")


def parse_search(body: bytes) -> SearchParams:
    """Validate a request body. Every failure is a bare ValueError with no detail."""
    try:
        data = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_members,
            parse_constant=_reject_constant,
        )
        request = SearchRequest.model_validate(data)
        times = {
            key: value
            for key, value in (
                ("started_from", request.started_from),
                ("started_before", request.started_before),
            )
            if value is not None
        }
        filters = trace_filters(QueryParams(times))
    except (ValueError, ValidationError, RecursionError):
        # Never chain: the cause can quote the submitted terms.
        raise ValueError("invalid search request") from None
    return SearchParams(
        tuple(request.terms),
        tuple(dict.fromkeys(request.fields)),
        filters,
        request.limit,
        request.cursor,
    )


def make_snippet(body: str, terms: tuple[str, ...]) -> str:
    """Return a plain-text excerpt around the first match, at most 200 characters."""
    words = sorted(
        {word for term in terms for word in _WORD.findall(term)}, key=len, reverse=True
    )[: MAX_TERMS * 4]
    found = (
        re.search("|".join(map(re.escape, words)), body, re.IGNORECASE)
        if words
        else None
    )
    start = max(0, found.start() - _BEFORE_MATCH) if found is not None else 0
    end = min(len(body), start + SNIPPET_CHARS)
    return (
        ("…" if start > 0 else "") + body[start:end] + ("…" if end < len(body) else "")
    )


def _tsquery(terms: tuple[str, ...]):
    config = sa.literal_column("'simple'::regconfig")
    parts = [sa.func.phraseto_tsquery(config, sa.cast(term, sa.Text)) for term in terms]
    query = parts[0]
    for part in parts[1:]:
        query = query.op("&&")(part)
    return query


async def _require_lexemes(db: AsyncSession, terms: tuple[str, ...]) -> None:
    """Reject a term that the ``simple`` parser reduces to nothing.

    ``phraseto_tsquery`` on such a term raises a NOTICE that quotes the term and
    yields an empty query, which would widen the match. ``to_tsvector`` runs the
    same parser and the same dictionary but stays silent on empty input, so the
    check comes first and a bad term never reaches ``phraseto_tsquery``. The
    Python ``_WORD`` test is only a cheap first filter: the parser's word rules
    depend on the database encoding and locale, so the database has the last say.
    """
    config = sa.literal_column("'simple'::regconfig")
    empty = [
        sa.func.length(sa.func.to_tsvector(config, sa.cast(term, sa.Text))) == 0
        for term in terms
    ]
    if await db.scalar(sa.select(sa.or_(*empty))):
        raise InvalidTerm


async def search_enabled(db: AsyncSession, project_id: UUID) -> bool:
    return bool(
        await db.scalar(
            sa.select(Project.search_text_enabled).where(Project.id == project_id)
        )
    )


async def search_spans(
    db: AsyncSession,
    project_id: UUID,
    window: tuple[datetime, datetime],
    params: SearchParams,
    after: Position | None,
) -> tuple[list[dict], Position | None] | None:
    """Return one page of hits, or None when the project has not opted in.

    Raises InvalidTerm, before the match query, when a term has no indexable word.
    """
    if not await search_enabled(db, project_id):
        return None
    await _require_lexemes(db, params.terms)
    start, end = window
    query = _tsquery(params.terms)
    fields = list(params.fields)
    keys = (
        sa.select(S.span_id, S.trace_id, S.started_at)
        .join(
            Span,
            sa.and_(
                Span.project_id == S.project_id,
                Span.span_id == S.span_id,
                Span.trace_id == S.trace_id,
            ),
        )
        .join(Project, Project.id == S.project_id)
        .where(
            Project.search_text_enabled.is_(True),
            S.project_id == project_id,
            trace_is_live(S.project_id, S.trace_id),
            S.started_at >= start,
            S.started_at < end,
            S.field.in_(fields),
            S.document.op("@@")(query),
        )
        .group_by(S.span_id, S.trace_id, S.started_at)
        .order_by(S.started_at.desc(), S.span_id.desc())
        .limit(params.limit + 1)
    )
    if after is not None:
        keys = keys.where(
            sa.tuple_(S.started_at, S.span_id) < sa.tuple_(after.started_at, after.id)
        )
    page = (await db.execute(keys)).all()
    last = page[params.limit - 1] if len(page) > params.limit else None
    page = page[: params.limit]
    if not page:
        return [], None

    texts: dict[UUID, list[tuple[str, str]]] = {}
    matched = await db.execute(
        sa.select(S.span_id, S.field, S.body)
        .where(
            S.project_id == project_id,
            S.span_id.in_([row.span_id for row in page]),
            S.field.in_(fields),
            S.document.op("@@")(query),
        )
        .order_by(S.span_id, S.field)
    )
    for row in matched.all():
        texts.setdefault(row.span_id, []).append((row.field, row.body))
    hits = [
        {
            "trace_id": str(row.trace_id),
            "span_id": str(row.span_id),
            "started_at": utc_text(row.started_at),
            "matches": [
                {"field": field, "snippet": make_snippet(body, params.terms)}
                for field, body in texts.get(row.span_id, [])
            ],
        }
        for row in page
    ]
    return hits, Position(last.started_at, last.span_id) if last is not None else None
