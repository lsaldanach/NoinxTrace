"""Owner-only steps for a restored copy, run while the runtime cannot connect.

A copy is older than the system it replaces. Work it still lists as pending may
have been sent since, and a key it lists as active may have been revoked since.
"""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ingest_keys import log_event
from app.db.models import IngestKey, Job, Project

_UNFINISHED = ("queued", "leased", "dispatching")


async def quarantine_outbound(db: AsyncSession) -> tuple[int, int, int]:
    """Hold restored jobs that could reach a provider; turn replay and judge off.

    Only an offline evaluation with a zero ceiling is left runnable. Every other
    operation, including one added later, is held whatever its ceiling. A held
    job becomes ``uncertain``: no worker claims it and its reservation stays.
    ``dispatched_at`` of a job that had not dispatched in the copy is the time of
    this step. Turning judging off clears ``judge_model``; the schema owner sets
    it again after approving the destination.

    Returns the jobs held, the projects with replay turned off and the projects
    with judging turned off.
    """
    held = await db.execute(
        sa.update(Job)
        .where(
            Job.state.in_(_UNFINISHED),
            sa.or_(Job.operation != "evaluation", Job.ceiling_units > 0),
        )
        .values(
            state="uncertain",
            lease_until=None,
            # Fences every lease handed out before the copy was taken.
            lease_version=Job.lease_version + 1,
            dispatched_at=sa.func.coalesce(
                Job.dispatched_at, sa.func.clock_timestamp()
            ),
        )
    )
    disabled = await db.execute(
        sa.update(Project).where(Project.replay_enabled).values(replay_enabled=False)
    )
    unjudged = await db.execute(
        sa.update(Project)
        .where(Project.judge_model.is_not(None))
        .values(judge_model=None)
    )
    return held.rowcount, disabled.rowcount, unjudged.rowcount


async def revoke_restored_key(
    db: AsyncSession, project_id: UUID, public_id: str
) -> bool:
    """Reapply a recorded revocation. False if the copy has no such key.

    Logs the same event as ``IngestKeyService.revoke``, which needs the ingest
    pepper that this step does not hold. A repeat keeps the first time and logs
    nothing.
    """
    this_key = (IngestKey.project_id == project_id, IngestKey.public_id == public_id)
    result = await db.execute(
        sa.update(IngestKey)
        .where(*this_key, IngestKey.revoked_at.is_(None))
        .values(revoked_at=sa.func.clock_timestamp())
    )
    if result.rowcount == 1:
        log_event("revoked", public_id)
        return True
    return await db.scalar(sa.select(sa.exists().where(*this_key)))
