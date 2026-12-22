"""Bounded SQL queries for the dashboard trace routes."""

from collections import defaultdict
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import Span, Trace
from app.lifecycle_scope import trace_is_live
from app.read.cursors import Position
from app.read.filters import TraceFilters
from app.read.presentation import span_summary, trace_summary

MAX_GRAPH_SPANS = 1024
_MAX_EVENTS_BYTES = 32 * 1024


async def list_traces(
    db: AsyncSession,
    project_id: UUID,
    window: tuple[datetime, datetime],
    filters: TraceFilters,
    after: Position | None,
    limit: int,
) -> tuple[list[dict], Position | None]:
    start, end = window
    query = sa.select(Trace).where(
        Trace.project_id == project_id,
        Trace.started_at >= start,
        Trace.started_at < end,
        trace_is_live(Trace.project_id, Trace.trace_id),
    )
    if after is not None:
        query = query.where(
            sa.tuple_(Trace.started_at, Trace.trace_id)
            < sa.tuple_(after.started_at, after.id)
        )

    match = []
    if filters.status is not None:
        match.append(Span.status == filters.status)
    if filters.model is not None:
        match.append(Span.model == filters.model)
    if filters.attributes is not None:
        match.append(Span.attributes.contains(filters.attributes))
    if match:
        query = query.where(
            sa.select(Span.span_id)
            .where(
                Span.project_id == Trace.project_id,
                Span.trace_id == Trace.trace_id,
                *match,
            )
            .exists()
        )

    query = query.order_by(Trace.started_at.desc(), Trace.trace_id.desc()).limit(
        limit + 1
    )
    rows = (await db.scalars(query)).all()
    last = rows[limit - 1] if len(rows) > limit else None
    return [trace_summary(row) for row in rows[:limit]], (
        Position(last.started_at, last.trace_id) if last is not None else None
    )


def graph_is_partial(edges: list[tuple[UUID, UUID | None]]) -> bool:
    """Check root reachability in linear time without walking a cycle."""
    children = defaultdict(list)
    for span_id, parent_id in edges:
        children[parent_id].append(span_id)
    reachable = 0
    pending = children.pop(None, [])
    while pending:
        reachable += 1
        span_id = pending.pop()
        pending.extend(children.pop(span_id, ()))
    return not edges or reachable != len(edges)


def _capture_state(column):
    state = column["state"].astext
    return sa.case(
        (state == "omitted", "omitted"),
        (state.in_(("masked", "captured", "truncated")), "masked"),
    )


def _error_field(key: str):
    item = Span.error[key]
    value = item.astext
    return sa.case(
        (
            (sa.func.jsonb_typeof(item) == "string")
            & (sa.func.char_length(value) <= 128),
            value,
        )
    )


async def trace_detail(
    db: AsyncSession,
    project_id: UUID,
    trace_id: UUID,
    after: Position | None,
    limit: int,
) -> tuple[dict, Position | None] | None:
    trace = await db.scalar(
        sa.select(Trace).where(
            Trace.project_id == project_id,
            Trace.trace_id == trace_id,
            trace_is_live(project_id, trace_id),
        )
    )
    if trace is None:
        return None

    scope = (Span.project_id == project_id, Span.trace_id == trace_id)
    edges = (
        (
            await db.execute(
                sa.select(Span.span_id, Span.parent_span_id)
                .where(*scope)
                .limit(MAX_GRAPH_SPANS + 1)
            )
        )
        .tuples()
        .all()
    )
    graph_checked = len(edges) <= MAX_GRAPH_SPANS

    parent = aliased(Span)
    parent_exists = (
        sa.select(parent.span_id)
        .where(
            parent.project_id == Span.project_id,
            parent.trace_id == Span.trace_id,
            parent.span_id == Span.parent_span_id,
        )
        .correlate(Span)
        .exists()
    )
    query = sa.select(
        Span.span_id,
        Span.parent_span_id,
        (Span.parent_span_id.is_not(None) & ~parent_exists).label("parent_missing"),
        Span.name,
        Span.kind,
        Span.status,
        Span.started_at,
        Span.duration_ns,
        Span.provider,
        Span.model,
        Span.input_tokens,
        Span.output_tokens,
        # Pre-policy rows can contain larger JSON objects than ingestion allows.
        sa.case(
            (
                sa.func.octet_length(sa.cast(Span.events, sa.Text))
                <= _MAX_EVENTS_BYTES,
                Span.events,
            )
        ).label("events"),
        _capture_state(Span.input).label("input_state"),
        _capture_state(Span.output).label("output_state"),
        _error_field("class").label("error_class"),
        _error_field("code").label("error_code"),
        Span.capture_policy_version,
    ).where(*scope)
    if after is not None:
        query = query.where(
            sa.tuple_(Span.started_at, Span.span_id)
            > sa.tuple_(after.started_at, after.id)
        )
    query = query.order_by(Span.started_at, Span.span_id).limit(limit + 1)
    rows = (await db.execute(query)).all()
    last = rows[limit - 1] if len(rows) > limit else None
    return (
        {
            "trace": {
                **trace_summary(trace),
                "partial": not graph_checked or graph_is_partial(edges),
                "graph_checked": graph_checked,
            },
            "spans": [span_summary(row) for row in rows[:limit]],
        },
        Position(last.started_at, last.span_id) if last is not None else None,
    )
