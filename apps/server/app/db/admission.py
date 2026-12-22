"""Non-blocking PostgreSQL transaction slots for short-lived API work."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Deployment-wide caps on the other requests that hold a slot while a client is
# still sending its body. The slot pool is sized to fit them beside ingest.
EVAL_SUBMIT_SLOTS = 4
PREVIEW_SLOTS = 4


def ingest_project_slots(max_in_flight: int) -> int:
    """One project's share, so slow senders cannot take every ingest slot."""
    return max(1, max_in_flight // 4)


class AdmissionBusy(Exception):
    """Every slot for the scope is held by another transaction."""


_TAKE = sa.text(
    """
    SELECT 1
    FROM generate_series(1, :limit) AS slot(number)
    WHERE pg_try_advisory_xact_lock(hashtextextended(:scope || ':' || slot.number, 0))
    LIMIT 1
    """
)


async def take_slot(db: AsyncSession, scope: str, limit: int) -> None:
    """Take one slot per scope in this transaction. Commit or rollback frees it."""
    if await db.scalar(_TAKE, {"scope": scope, "limit": limit}) is None:
        raise AdmissionBusy


@asynccontextmanager
async def held_slot(
    sessions: async_sessionmaker[AsyncSession], *slots: tuple[str, int]
) -> AsyncIterator[None]:
    """Hold one slot per (scope, limit) on its own connection while working elsewhere.

    Slots are taken in the order given, so put the narrow share first. They
    share one transaction, so a refusal keeps none of them. The transaction writes nothing, so it is closed by rollback. A connection
    lost meanwhile cannot turn finished work into an error: PostgreSQL has
    already freed the slot.
    """
    async with sessions() as db:
        for scope, limit in slots:
            await take_slot(db, scope, limit)
        yield
