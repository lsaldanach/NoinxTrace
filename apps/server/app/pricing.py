"""Snapshot server-owned token estimates for newly accepted model spans."""

from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import Price, Span, UsageEstimate


def estimate(
    input_tokens: int | None,
    output_tokens: int | None,
    started_at: datetime,
    rate: Price | None,
) -> tuple[str, UUID | None, Decimal | None]:
    if input_tokens is None or output_tokens is None:
        return "missing_usage", None, None
    if (
        rate is None
        or started_at < rate.effective_from
        or (rate.effective_until is not None and started_at >= rate.effective_until)
    ):
        return "missing_price", None, None

    # The database rate and token limits fit exactly at this precision.
    with localcontext() as context:
        context.prec = 38
        amount = (
            input_tokens * rate.input_per_million
            + output_tokens * rate.output_per_million
        ).scaleb(-6)
    return "estimated", rate.id, amount


async def record_estimates(
    db: AsyncSession, project_id: UUID, span_ids: list[UUID]
) -> None:
    if not span_ids:
        return
    # Choose the latest start for the exact provider/model at occurrence time.
    # An expired latest version leaves a gap, even if an older version is open.
    rate_lookup = (
        sa.select(Price)
        .where(
            Price.provider == Span.provider,
            Price.model == Span.model,
            Price.effective_from <= Span.started_at,
            Span.input_tokens.is_not(None),
            Span.output_tokens.is_not(None),
        )
        .order_by(Price.effective_from.desc())
        .limit(1)
        .correlate(Span)
        .lateral()
    )
    rate = aliased(Price, rate_lookup)
    spans = await db.execute(
        sa.select(
            Span.span_id, Span.started_at, Span.input_tokens, Span.output_tokens, rate
        )
        .select_from(Span)
        .outerjoin(rate_lookup, sa.true())
        .where(Span.project_id == project_id, Span.span_id.in_(span_ids))
    )
    rows = []
    for span_id, started_at, input_tokens, output_tokens, matched_rate in spans:
        state, price_id, amount = estimate(
            input_tokens, output_tokens, started_at, matched_rate
        )
        rows.append(
            {
                "project_id": project_id,
                "span_id": span_id,
                "state": state,
                "price_id": price_id,
                "amount": amount,
            }
        )
    await db.execute(sa.insert(UsageEstimate), rows)
