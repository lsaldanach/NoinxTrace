"""Aggregate complete traces and their recorded leaf model calls in PostgreSQL."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import Price, Span, Trace, UsageEstimate
from app.lifecycle_scope import trace_is_live

MAX_BUCKETS = 1024


class MetricsTooLarge(Exception):
    """The full set of price groups and unknown states exceeds the read limit."""


async def trace_metrics(
    db: AsyncSession,
    project_id: UUID,
    trace_id: UUID | None,
    window: tuple[datetime, datetime] | None,
) -> dict:
    traces = sa.select(Trace.project_id, Trace.trace_id).where(
        Trace.project_id == project_id, trace_is_live(Trace.project_id, Trace.trace_id)
    )
    if trace_id is not None:
        traces = traces.where(Trace.trace_id == trace_id)
    else:
        assert window is not None
        start, end = window
        traces = traces.where(Trace.started_at >= start, Trace.started_at < end)
    scope = traces.cte("selected_traces")
    span_scope = (Span.project_id == scope.c.project_id) & (
        Span.trace_id == scope.c.trace_id
    )

    # PostgreSQL EXTRACT returns exact numeric seconds, including microseconds.
    started_ns = sa.extract("epoch", Span.started_at) * 1_000_000_000
    timing = (
        sa.select(
            (
                sa.func.max(started_ns + Span.duration_ns) - sa.func.min(started_ns)
            ).label("elapsed"),
            sa.func.sum(Span.duration_ns).label("summed"),
        )
        .select_from(scope)
        .outerjoin(Span, span_scope)
        .group_by(scope.c.trace_id)
        .subquery()
    )
    totals = (
        await db.execute(
            sa.select(
                sa.func.count().label("trace_count"),
                sa.func.sum(timing.c.elapsed).label("elapsed"),
                sa.func.sum(timing.c.summed).label("summed"),
            ).select_from(timing)
        )
    ).one()

    child = aliased(Span)
    has_child = (
        sa.select(child.span_id)
        .where(
            child.project_id == Span.project_id,
            child.trace_id == Span.trace_id,
            child.parent_span_id == Span.span_id,
        )
        .correlate(Span)
        .exists()
    )
    buckets = (
        await db.execute(
            sa.select(
                UsageEstimate.state,
                Price.currency,
                Price.version,
                Price.provider,
                Price.model,
                sa.func.count().label("calls"),
                sa.func.count(Span.input_tokens).label("recorded_inputs"),
                sa.func.count(Span.output_tokens).label("recorded_outputs"),
                sa.func.sum(Span.input_tokens).label("input_tokens"),
                sa.func.sum(Span.output_tokens).label("output_tokens"),
                sa.func.sum(UsageEstimate.amount).label("amount"),
            )
            .select_from(scope)
            .join(Span, span_scope)
            .outerjoin(
                UsageEstimate,
                (UsageEstimate.project_id == Span.project_id)
                & (UsageEstimate.span_id == Span.span_id),
            )
            .outerjoin(Price, Price.id == UsageEstimate.price_id)
            .where(Span.kind == "model", ~has_child)
            .group_by(
                UsageEstimate.state,
                Price.currency,
                Price.version,
                Price.provider,
                Price.model,
            )
            .order_by(Price.currency, Price.version, Price.provider, Price.model)
            .limit(MAX_BUCKETS + 1)
        )
    ).all()
    if len(buckets) > MAX_BUCKETS:
        raise MetricsTooLarge

    calls = sum(row.calls for row in buckets)
    inputs = sum(row.recorded_inputs for row in buckets)
    outputs = sum(row.recorded_outputs for row in buckets)
    unknown_cost = {}
    spend = []
    for row in buckets:
        if row.amount is None:
            unknown_cost[row.state or "not_estimated"] = row.calls
        else:
            spend.append(
                {
                    "currency": row.currency,
                    "price_version": row.version,
                    "provider": row.provider,
                    "model": row.model,
                    "estimated_calls": row.calls,
                    "amount": format(row.amount, "f"),
                }
            )

    return {
        "trace_count": totals.trace_count,
        "elapsed_trace_ns_sum": int(totals.elapsed or 0),
        "span_duration_ns_sum": int(totals.summed or 0),
        "leaf_model_calls": calls,
        "known_input_tokens": sum(row.input_tokens or 0 for row in buckets)
        if inputs
        else None,
        "known_output_tokens": sum(row.output_tokens or 0 for row in buckets)
        if outputs
        else None,
        "missing_input_calls": calls - inputs,
        "missing_output_calls": calls - outputs,
        "unknown_cost_calls": sum(unknown_cost.values()),
        "unknown_cost_by_reason": unknown_cost,
        "estimated_spend": spend,
    }
