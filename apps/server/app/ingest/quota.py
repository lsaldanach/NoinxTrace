"""Joint project and key token buckets, committed before reading a request."""

from datetime import datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.settings import IngestQuotaSettings
from app.db.models import ingest_quota_buckets as buckets

# Refill exactly per_minute units per microsecond, with no floating-point slack.
TOKEN = 60_000_000


def available_units(
    burst: int, per_minute: int, now: datetime, previous: tuple[int, datetime] | None
) -> tuple[int, datetime]:
    capacity = burst * TOKEN
    if previous is None:
        return capacity, now
    units, last = previous
    # A backward database clock step must not let an interval refill twice.
    now = max(last, now)
    micros = (now - last) // timedelta(microseconds=1)
    return min(capacity, units + micros * per_minute), now


class IngestQuota:
    def __init__(
        self, settings: IngestQuotaSettings, sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        self._settings = settings
        self._sessions = sessions

    async def take(self, project_id: UUID, key_id: str) -> int | None:
        """Consume one token from both scopes or return a whole-second backoff."""
        async with self._sessions.begin() as db:
            await db.execute(sa.text("SET LOCAL statement_timeout = '2s'"))
            # Serialize both scopes, including requests creating the first rows.
            await db.execute(
                sa.select(
                    sa.func.pg_advisory_xact_lock(
                        sa.func.hashtextextended(f"ingest-quota:{project_id}", 0)
                    )
                )
            )
            now = await db.scalar(sa.select(sa.func.clock_timestamp()))
            rows = await db.execute(
                sa.select(buckets.c.key_id, buckets.c.units, buckets.c.refilled_at)
                .where(buckets.c.project_id == project_id)
                .where(sa.or_(buckets.c.key_id.is_(None), buckets.c.key_id == key_id))
            )
            previous = {key: (units, last) for key, units, last in rows}
            updates = []
            retry_after = 0
            for scope, burst, rate in (
                (None, self._settings.burst, self._settings.per_minute),
                (key_id, self._settings.key_burst, self._settings.key_per_minute),
            ):
                units, at = available_units(burst, rate, now, previous.get(scope))
                if units < TOKEN:
                    units_per_second = rate * 1_000_000
                    delay = (TOKEN - units + units_per_second - 1) // units_per_second
                    retry_after = max(retry_after, delay)
                updates.append(
                    {
                        "project_id": project_id,
                        "key_id": scope,
                        "units": units - TOKEN,
                        "refilled_at": at,
                    }
                )
            if retry_after:
                return retry_after
            write = insert(buckets).values(updates)
            await db.execute(
                write.on_conflict_do_update(
                    index_elements=[buckets.c.project_id, buckets.c.key_id],
                    set_={
                        "units": write.excluded.units,
                        "refilled_at": write.excluded.refilled_at,
                    },
                )
            )
            return None
