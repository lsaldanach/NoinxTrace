"""Shared read and mutation guards for a trace marked for deletion."""

import sqlalchemy as sa
from sqlalchemy.orm import aliased

from app.db.models import (
    DatasetCase,
    DatasetRevision,
    Project,
    Trace,
    TraceDeletion,
)


def revision_in_window(project_id, created_at):
    cutoff = (
        sa.select(Project.dataset_before)
        .where(Project.id == project_id)
        .scalar_subquery()
    )
    return sa.or_(cutoff.is_(None), created_at >= cutoff)


def trace_is_live(project_id, trace_id):
    """Neither marked for deletion nor older than the project's expiry boundary.

    The boundary hides expired traces before their cleanup batches reach them.
    """
    marked = (
        sa.select(1)
        .where(
            TraceDeletion.project_id == project_id, TraceDeletion.trace_id == trace_id
        )
        .correlate_except(TraceDeletion)
        .exists()
    )
    trace, project = aliased(Trace), aliased(Project)
    expired = (
        sa.select(1)
        .select_from(trace)
        .join(project, project.id == trace.project_id)
        .where(
            trace.project_id == project_id,
            trace.trace_id == trace_id,
            trace.started_at < project.ingest_before,
        )
        .correlate_except(trace, project)
        .exists()
    )
    return sa.and_(~marked, ~expired)


def revision_is_clean(project_id, revision_id):
    """Keep comparisons hidden while any source trace is being purged."""
    expired = (
        sa.select(1)
        .where(
            DatasetRevision.project_id == project_id,
            DatasetRevision.id == revision_id,
            ~revision_in_window(DatasetRevision.project_id, DatasetRevision.created_at),
        )
        .correlate_except(DatasetRevision)
        .exists()
    )
    pending = (
        sa.select(1)
        .select_from(DatasetCase)
        .join(
            TraceDeletion,
            sa.and_(
                TraceDeletion.project_id == DatasetCase.project_id,
                TraceDeletion.trace_id == DatasetCase.source_trace_id,
            ),
        )
        .where(
            DatasetCase.project_id == project_id,
            DatasetCase.revision_id == revision_id,
            TraceDeletion.completed_at.is_(None),
        )
        .correlate_except(DatasetCase, TraceDeletion)
        .exists()
    )
    return ~expired & ~pending


def revision_sources_unexpired(project_id, revision_id):
    """No source trace of the revision is waiting to be removed by expiry."""
    expired = (
        sa.select(1)
        .select_from(DatasetCase)
        .join(
            Trace,
            sa.and_(
                Trace.project_id == DatasetCase.project_id,
                Trace.trace_id == DatasetCase.source_trace_id,
            ),
        )
        .join(Project, Project.id == Trace.project_id)
        .where(
            DatasetCase.project_id == project_id,
            DatasetCase.revision_id == revision_id,
            Trace.started_at < Project.ingest_before,
        )
        .correlate_except(DatasetCase, Trace, Project)
        .exists()
    )
    return ~expired
