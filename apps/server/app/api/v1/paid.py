"""Checks and settlement shared by the routes that pay for a provider call."""

import contextlib
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal

import sqlalchemy as sa
from fastapi import Request

from app.api.v1.deps import ProjectAccess, get_context
from app.core.sessions import session_digest
from app.db.models import BrowserSession, Price, Principal
from app.jobs.service import JobService, Lease
from app.provider_gateway import Route


def cents(amount: Decimal) -> int:
    return int(amount.scaleb(2).to_integral_value(rounding=ROUND_CEILING))


async def settle_not_charged(jobs: JobService, lease: Lease) -> None:
    """Release the reservation of a call the provider cannot bill.

    If that cannot be recorded, hold it as an unknown outcome.
    """
    # Any error here leaves the reservation to be held below.
    with contextlib.suppress(Exception):
        if await jobs.complete(lease, actual_units=0, succeeded=False):
            return
    await jobs.mark_uncertain(lease)


def session_live(request: Request, access: ProjectAccess) -> sa.ColumnElement[bool]:
    idle = timedelta(seconds=get_context(request).settings.session_idle_seconds)
    now = sa.func.statement_timestamp()
    return (
        sa.select(BrowserSession.token_digest)
        .join(Principal, Principal.id == BrowserSession.principal_id)
        .where(
            BrowserSession.token_digest == session_digest(access.auth.token),
            BrowserSession.principal_id == access.auth.principal.principal_id,
            BrowserSession.revoked_at.is_(None),
            BrowserSession.expires_at > now,
            BrowserSession.last_seen_at > now - idle,
            Principal.disabled_at.is_(None),
        )
        .exists()
    )


def price_active(route: Route, price: Price) -> sa.ColumnElement[bool]:
    """Require that the price used for the ceiling is still the one in force."""
    now = sa.func.statement_timestamp()
    active_price_id = (
        sa.select(Price.id)
        .where(
            Price.provider == route.provider,
            Price.model == route.model,
            Price.effective_from <= now,
        )
        .order_by(Price.effective_from.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    return (
        sa.select(Price.id)
        .where(
            Price.id == active_price_id,
            Price.id == price.id,
            Price.version == price.version,
            Price.currency == price.currency,
            Price.input_per_million == price.input_per_million,
            Price.output_per_million == price.output_per_million,
            Price.effective_from == price.effective_from,
            Price.effective_until.is_not_distinct_from(price.effective_until),
            sa.or_(Price.effective_until.is_(None), Price.effective_until > now),
        )
        .exists()
    )
