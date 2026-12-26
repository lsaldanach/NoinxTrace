"""Owner-only retention batches. The runtime role can only mark traces."""

from collections import Counter
from datetime import timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import (
    Dataset,
    DatasetCaptureContent,
    DatasetCase,
    DatasetRevision,
    DeletedSpan,
    EvalJudgement,
    EvalResult,
    EvalRun,
    EvalRunOutput,
    EvalSummary,
    Job,
    Project,
    ProjectJobBudget,
    ReplayResult,
    RetentionEvent,
    Span,
    Trace,
    TraceDeletion,
)
from app.ingest.search_text import lock_search_project

MAX_BATCH_SIZE = 100
MINIMUM_DAYS = {"jobs": 1, "markers": 90}
_PRE_DISPATCH = ("queued", "leased")
_TERMINAL = ("succeeded", "failed", "cancelled")


async def _lock(db: AsyncSession, project_id: UUID) -> None:
    await db.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
    await lock_search_project(db, project_id, shared=False)
    if not await db.get(Project, project_id):
        raise ValueError("No such project")


async def reconcile_trace(db: AsyncSession, project_id: UUID, trace_id: UUID) -> None:
    """Reapply an independently recorded deletion while the restore is isolated."""
    await _lock(db, project_id)
    statement = insert(TraceDeletion).values(
        project_id=project_id, trace_id=trace_id, reason="restore"
    )
    # A stale backup may contain live rows even when a marker was imported.
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[TraceDeletion.project_id, TraceDeletion.trace_id],
            set_={"completed_at": None},
            where=sa.select(Trace.trace_id)
            .where(
                Trace.project_id == project_id,
                Trace.trace_id == trace_id,
            )
            .exists(),
        )
    )
    await db.execute(
        sa.insert(RetentionEvent).values(
            project_id=project_id, data_class="reconcile", removed=0
        )
    )


async def _drop_jobs(db: AsyncSession, project_id: UUID, job_ids: list[UUID]) -> int:
    # All job writers take the shared project lock before job or budget rows.
    # Dispatched and uncertain jobs never reach this helper.
    for result_table in (ReplayResult, EvalJudgement):
        await db.execute(
            sa.delete(result_table).where(
                result_table.project_id == project_id,
                result_table.job_id.in_(job_ids),
            )
        )
    removed = (
        await db.execute(
            sa.delete(Job)
            .where(Job.project_id == project_id, Job.id.in_(job_ids))
            .returning(Job.state, Job.ceiling_units)
        )
    ).all()
    released = sum(ceiling for state, ceiling in removed if state in _PRE_DISPATCH)
    if released:
        await db.execute(
            sa.update(ProjectJobBudget)
            .where(ProjectJobBudget.project_id == project_id)
            .values(held_units=ProjectJobBudget.held_units - released)
        )
    return len(removed)


async def _drop_runs(db: AsyncSession, project_id: UUID, candidates, limit: int) -> int:
    # Delete leaves first to preserve the immutable baseline foreign key.
    child = aliased(EvalRun)
    run_ids = list(
        await db.scalars(
            sa.select(EvalRun.id)
            .where(
                EvalRun.project_id == project_id,
                EvalRun.id.in_(candidates),
                ~sa.select(child.id)
                .where(
                    child.project_id == project_id,
                    child.baseline_run_id == EvalRun.id,
                )
                .exists(),
            )
            .order_by(EvalRun.id)
            .limit(limit)
        )
    )
    if not run_ids:
        return 0
    sizes = Counter()
    for child_table in (EvalRunOutput, EvalResult):
        counted = await db.execute(
            sa.select(child_table.run_id, sa.func.count())
            .where(
                child_table.project_id == project_id,
                child_table.run_id.in_(run_ids),
            )
            .group_by(child_table.run_id)
        )
        sizes.update(dict(counted.all()))
    # A comparison goes whole, so a partial one is never readable. One batch
    # takes several only while their outputs and results fit the batch size.
    total = 0
    for index, run_id in enumerate(run_ids):
        total += sizes[run_id]
        if index and total > limit:
            del run_ids[index:]
            break
    # A run's own job and its judge jobs, which point at it without a foreign
    # key. Dispatched and uncertain ones stay: they hold ids, digests and
    # amounts only, and can still be reconciled after the run is gone.
    removable = (
        Job.project_id == project_id,
        sa.or_(
            sa.and_(Job.operation == "evaluation", Job.grant_id.in_(run_ids)),
            sa.and_(Job.operation == "judge", Job.source_id.in_(run_ids)),
        ),
        Job.state.in_(_PRE_DISPATCH + _TERMINAL),
    )
    # The evaluation job goes last: a run that survives between batches is
    # unreadable without it.
    job_ids = list(
        await db.scalars(
            sa.select(Job.id)
            .where(*removable)
            .order_by(Job.operation == "evaluation", Job.id)
            .limit(limit)
        )
    )
    if job_ids:
        await _drop_jobs(db, project_id, job_ids)
        # Keep the runs until later batches have drained the rest of their jobs.
        if await db.scalar(sa.select(sa.select(Job.id).where(*removable).exists())):
            return len(job_ids)
    for child_table in (EvalRunOutput, EvalResult, EvalSummary):
        await db.execute(
            sa.delete(child_table).where(
                child_table.project_id == project_id,
                child_table.run_id.in_(run_ids),
            )
        )
    await db.execute(
        sa.delete(EvalRun).where(
            EvalRun.project_id == project_id,
            EvalRun.id.in_(run_ids),
        )
    )
    return len(run_ids)


async def _drain_trace(
    db: AsyncSession, project_id: UUID, trace_id: UUID, limit: int
) -> int:
    revisions = sa.select(DatasetCase.revision_id).where(
        DatasetCase.project_id == project_id,
        DatasetCase.source_trace_id == trace_id,
    )
    runs = sa.select(EvalRun.id).where(
        EvalRun.project_id == project_id,
        EvalRun.revision_id.in_(revisions),
    )
    if removed := await _drop_runs(db, project_id, runs, limit):
        return removed
    spans = list(
        await db.scalars(
            sa.select(Span.span_id)
            .where(
                Span.project_id == project_id,
                Span.trace_id == trace_id,
            )
            .order_by(Span.started_at, Span.span_id)
            .limit(limit)
        )
    )
    if not spans:
        await db.execute(
            sa.delete(Trace).where(
                Trace.project_id == project_id,
                Trace.trace_id == trace_id,
            )
        )
        await db.execute(
            sa.update(TraceDeletion)
            .where(
                TraceDeletion.project_id == project_id,
                TraceDeletion.trace_id == trace_id,
            )
            .values(completed_at=sa.func.clock_timestamp())
        )
        return 1

    # A source can have unbounded replay jobs and dataset snapshots. Drain
    # their fan-out before the per-span cascades for projection and usage.
    capture = DatasetCaptureContent
    keys = (
        sa.select(capture.revision_id, capture.position)
        .where(
            capture.project_id == project_id,
            capture.source_span_id.in_(spans),
        )
        .limit(limit)
    )
    snapshots = await db.execute(
        sa.delete(capture).where(
            capture.project_id == project_id,
            sa.tuple_(capture.revision_id, capture.position).in_(keys),
        )
    )
    if snapshots.rowcount:
        return snapshots.rowcount

    job_ids = list(
        await db.scalars(
            sa.select(Job.id)
            .where(
                Job.project_id == project_id,
                Job.operation == "replay",
                Job.source_id.in_(spans),
                Job.state.in_(_PRE_DISPATCH + _TERMINAL),
            )
            .limit(limit)
        )
    )
    if job_ids:
        return await _drop_jobs(db, project_id, job_ids)

    results = await db.execute(
        sa.delete(ReplayResult).where(
            ReplayResult.project_id == project_id,
            ReplayResult.job_id.in_(
                sa.select(ReplayResult.job_id)
                .where(
                    ReplayResult.project_id == project_id,
                    ReplayResult.source_span_id.in_(spans),
                )
                .limit(limit)
            ),
        )
    )
    if results.rowcount:
        return results.rowcount

    await db.execute(
        insert(DeletedSpan)
        .values([{"project_id": project_id, "span_id": span_id} for span_id in spans])
        .on_conflict_do_nothing()
    )
    await db.execute(
        sa.delete(Span).where(
            Span.project_id == project_id,
            Span.trace_id == trace_id,
            Span.span_id.in_(spans),
        )
    )
    return len(spans)


async def _traces(db, project_id, cutoff, limit):
    trace_id = await db.scalar(
        sa.select(TraceDeletion.trace_id)
        .where(
            TraceDeletion.project_id == project_id,
            TraceDeletion.completed_at.is_(None),
        )
        .order_by(TraceDeletion.marked_at, TraceDeletion.trace_id)
        .limit(1)
    )
    if trace_id is not None:
        return await _drain_trace(db, project_id, trace_id, limit)
    if cutoff is None:
        return 0
    trace_id = await db.scalar(
        sa.select(Trace.trace_id)
        .where(
            Trace.project_id == project_id,
            Trace.started_at < cutoff,
        )
        .order_by(Trace.started_at, Trace.trace_id)
        .limit(1)
    )
    if trace_id is None:
        # A client clock ahead of the server never reaches the cutoff, so such
        # a trace ages from its last write. The stable clock keeps the index.
        trace_id = await db.scalar(
            sa.select(Trace.trace_id)
            .where(
                Trace.project_id == project_id,
                Trace.started_at > sa.func.statement_timestamp(),
                Trace.updated_at < cutoff,
            )
            .order_by(Trace.started_at, Trace.trace_id)
            .limit(1)
        )
    if trace_id is None:
        return 0
    await db.execute(
        insert(TraceDeletion)
        .values(
            project_id=project_id,
            trace_id=trace_id,
            reason="expiry",
        )
        .on_conflict_do_update(
            index_elements=[TraceDeletion.project_id, TraceDeletion.trace_id],
            set_={"completed_at": None},
        )
    )
    return 1


async def _datasets(db, project_id, cutoff, limit):
    revision_id = await db.scalar(
        sa.select(DatasetRevision.id)
        .where(
            DatasetRevision.project_id == project_id,
            DatasetRevision.created_at < cutoff,
        )
        .order_by(DatasetRevision.created_at, DatasetRevision.id)
        .limit(1)
    )
    if revision_id is None:
        return await _delete_old(
            db,
            Dataset,
            Dataset.id,
            Dataset.created_at,
            project_id,
            cutoff,
            limit,
            ~sa.select(DatasetRevision.id)
            .where(
                DatasetRevision.project_id == project_id,
                DatasetRevision.dataset_id == Dataset.id,
            )
            .exists(),
        )
    runs = sa.select(EvalRun.id).where(
        EvalRun.project_id == project_id,
        EvalRun.revision_id == revision_id,
    )
    if removed := await _drop_runs(db, project_id, runs, limit):
        return removed
    for table in (DatasetCaptureContent, DatasetCase):
        await db.execute(
            sa.delete(table).where(
                table.project_id == project_id,
                table.revision_id == revision_id,
            )
        )
    await db.execute(
        sa.delete(DatasetRevision).where(
            DatasetRevision.project_id == project_id,
            DatasetRevision.id == revision_id,
        )
    )
    return 1


async def _evaluations(db, project_id, cutoff, limit):
    # Only old runs, and _drop_runs skips any that another run still compares
    # against: a baseline outlives every run that references it.
    old = sa.select(EvalRun.id).where(
        EvalRun.project_id == project_id,
        EvalRun.created_at < cutoff,
    )
    return await _drop_runs(db, project_id, old, limit)


async def _jobs(db, project_id, cutoff, limit):
    job_ids = list(
        await db.scalars(
            sa.select(Job.id)
            .where(
                Job.project_id == project_id,
                Job.created_at < cutoff,
                Job.state.in_(_TERMINAL),
                # The run policy sets the lifetime of a run's own job and of its
                # judge jobs, so a verdict never goes before its run.
                sa.or_(
                    Job.operation == "replay",
                    ~sa.select(EvalRun.id)
                    .where(
                        EvalRun.project_id == project_id,
                        EvalRun.id
                        == sa.case(
                            (Job.operation == "judge", Job.source_id),
                            else_=Job.grant_id,
                        ),
                    )
                    .exists(),
                ),
            )
            .order_by(Job.created_at, Job.id)
            .limit(limit)
        )
    )
    return await _drop_jobs(db, project_id, job_ids) if job_ids else 0


async def _delete_old(
    db, table, key, timestamp, project_id, cutoff, limit, *conditions
):
    old = (
        sa.select(key)
        .where(table.project_id == project_id, timestamp < cutoff, *conditions)
        .order_by(timestamp, key)
        .limit(limit)
    )
    result = await db.execute(
        sa.delete(table).where(
            table.project_id == project_id,
            key.in_(old),
        )
    )
    return result.rowcount


async def _markers(db, project_id, cutoff, limit):
    return await _delete_old(
        db,
        TraceDeletion,
        TraceDeletion.trace_id,
        TraceDeletion.completed_at,
        project_id,
        cutoff,
        limit,
    ) or await _delete_old(
        db,
        DeletedSpan,
        DeletedSpan.span_id,
        DeletedSpan.deleted_at,
        project_id,
        cutoff,
        limit,
    )


async def _audit(db, project_id, cutoff, limit):
    return await _delete_old(
        db,
        RetentionEvent,
        RetentionEvent.id,
        RetentionEvent.occurred_at,
        project_id,
        cutoff,
        limit,
    )


_SWEEPS = {
    "deletions": _traces,
    "traces": _traces,
    "datasets": _datasets,
    "evaluations": _evaluations,
    "jobs": _jobs,
    "markers": _markers,
    "audit": _audit,
}
DATA_CLASSES = tuple(_SWEEPS)


async def sweep(
    db: AsyncSession, project_id: UUID, data_class: str, *, days: int | None, limit: int
) -> int:
    """Apply one transaction of an explicit project policy. Zero means idle."""
    if data_class not in _SWEEPS or not 1 <= limit <= MAX_BATCH_SIZE:
        raise ValueError("Invalid retention class or batch size")
    if data_class == "deletions":
        if days is not None:
            raise ValueError("Pending deletions do not use an age")
    elif days is None or not MINIMUM_DAYS.get(data_class, 1) <= days <= 3650:
        raise ValueError("Invalid retention age")

    await _lock(db, project_id)
    cutoff = None
    moved = False
    if days is not None:
        cutoff = await db.scalar(sa.select(sa.func.clock_timestamp())) - timedelta(
            days=days
        )
    if data_class in ("traces", "datasets"):
        column = (
            Project.ingest_before if data_class == "traces" else Project.dataset_before
        )
        before = await db.scalar(sa.select(column).where(Project.id == project_id))
        cutoff = await db.scalar(
            sa.update(Project)
            .where(Project.id == project_id)
            .values({column: sa.func.greatest(column, cutoff)})
            .returning(column)
        )
        moved = cutoff != before
    elif data_class == "markers":
        # A marker may go only once expiry already blocks what it blocked.
        before = await db.scalar(
            sa.select(Project.ingest_before).where(Project.id == project_id)
        )
        if before is None:
            raise ValueError("Enable trace expiry before expiring deletion markers")
        cutoff = min(cutoff, before)
    processed = await _SWEEPS[data_class](db, project_id, cutoff, limit)
    # A moved boundary hides data at once, so it is recorded even with no work.
    if (processed or moved) and data_class != "audit":
        await db.execute(
            sa.insert(RetentionEvent).values(
                project_id=project_id,
                data_class=data_class,
                removed=processed,
                age_days=days,
                boundary=cutoff,
            )
        )
    return processed
