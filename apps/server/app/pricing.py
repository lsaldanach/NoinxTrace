"""Versioned token prices and estimates for newly accepted model spans."""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import Price, Span, UsageEstimate


class PriceScheduleError(Exception):
    """The requested price would conflict with the existing schedule."""


async def list_prices(db: AsyncSession) -> Sequence[Price]:
    return (
        await db.scalars(
            sa.select(Price).order_by(Price.provider, Price.model, Price.effective_from)
        )
    ).all()


async def set_price(
    db: AsyncSession,
    provider: str,
    model: str,
    input_per_million: Decimal,
    output_per_million: Decimal,
    effective_from: datetime | None = None,
) -> Price:
    """Append one USD version in the caller's schema-owner transaction."""
    # The lock works even when the pair has no existing row. Read the clock
    # and the catalog after acquiring it, under the default READ COMMITTED.
    await db.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtextextended(f"price-catalog:{provider}:{model}", 0)
            )
        )
    )
    if effective_from is None:
        effective_from = await db.scalar(sa.select(sa.func.clock_timestamp()))
    pair = (Price.provider == provider, Price.model == model)
    latest = await db.scalar(
        sa.select(Price).where(*pair).order_by(Price.effective_from.desc()).limit(1)
    )
    if latest is not None:
        if effective_from <= latest.effective_from:
            raise PriceScheduleError(
                "Effective time must be later than the latest version"
            )
        # The only overlapping row we can close is the latest, if open.
        overlap = sa.or_(
            Price.effective_until > effective_from,
            sa.and_(Price.effective_until.is_(None), Price.id != latest.id),
        )
        if await db.scalar(sa.select(sa.exists().where(*pair, overlap))):
            raise PriceScheduleError(
                "Effective time overlaps an existing price interval"
            )
        if latest.effective_until is None:
            latest.effective_until = effective_from
    price_id = uuid4()
    price = Price(
        id=price_id,
        provider=provider,
        model=model,
        version=price_id.hex,
        currency="USD",
        input_per_million=input_per_million,
        output_per_million=output_per_million,
        effective_from=effective_from,
    )
    db.add(price)
    return price


async def latest_price(
    db: AsyncSession, provider: str, model: str, at: datetime
) -> Price | None:
    """Pick the latest start. The estimate checks its exclusive end."""
    return await db.scalar(
        sa.select(Price)
        .where(
            Price.provider == provider,
            Price.model == model,
            Price.effective_from <= at,
        )
        .order_by(Price.effective_from.desc())
        .limit(1)
    )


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
