"""Project-scoped dataset writes and immutable revision reads."""

from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.dataset_validation import (
    MAX_BODY_BYTES,
    CaptureCase,
    RevisionRequest,
    value_size,
)
from app.db.models import (
    Dataset,
    DatasetCaptureContent,
    DatasetCase,
    DatasetRevision,
    Span,
    SpanSearchText,
)
from app.ingest.search_text import lock_search_project, redact_projected_text
from app.lifecycle_scope import revision_in_window, trace_is_live
from app.read.cursors import Position, utc_text
from app.read.search import search_enabled

MAX_DATASETS_PER_PROJECT = 100
MAX_REVISIONS_PER_PROJECT = 1000


class DatasetQuotaExceeded(Exception):
    """The project has reached its stored dataset or revision limit."""


class RevisionConflict(Exception):
    pass


class SourceUnavailable(Exception):
    pass


async def create_dataset(db: AsyncSession, project_id: UUID, name: str) -> UUID:
    # Count and insert under the same exclusive project lock as retention.
    await lock_search_project(db, project_id, shared=False)
    stored = await db.scalar(
        sa.select(sa.func.count())
        .select_from(Dataset)
        .where(Dataset.project_id == project_id)
    )
    if stored >= MAX_DATASETS_PER_PROJECT:
        raise DatasetQuotaExceeded
    dataset_id = uuid4()
    db.add(Dataset(id=dataset_id, project_id=project_id, name=name))
    await db.flush()
    return dataset_id


def _revision_summary(revision_id, version, created_at) -> dict:
    return {
        "revision_id": str(revision_id),
        "version": version,
        "created_at": utc_text(created_at),
    }


async def list_datasets(
    db: AsyncSession, project_id: UUID, after: Position | None, limit: int
) -> tuple[list[dict], Position | None]:
    """Return one newest-first page of datasets and where the next one starts.

    A dataset older than the expiry boundary is listed only while it still has a
    revision inside it; retention deletes the others.
    """
    in_window = (
        DatasetRevision.project_id == project_id,
        DatasetRevision.dataset_id == Dataset.id,
        revision_in_window(DatasetRevision.project_id, DatasetRevision.created_at),
    )
    latest = (
        sa.select(
            DatasetRevision.id.label("revision_id"),
            DatasetRevision.version.label("revision_version"),
            DatasetRevision.created_at.label("revision_created_at"),
        )
        .where(*in_window)
        .order_by(DatasetRevision.created_at.desc(), DatasetRevision.id.desc())
        .limit(1)
        .lateral("latest_revision")
    )
    query = (
        sa.select(Dataset.id, Dataset.name, Dataset.created_at, latest)
        .outerjoin(latest, sa.true())
        .where(
            Dataset.project_id == project_id,
            sa.or_(
                revision_in_window(Dataset.project_id, Dataset.created_at),
                latest.c.revision_id.is_not(None),
            ),
        )
        .order_by(Dataset.created_at.desc(), Dataset.id.desc())
        .limit(limit + 1)
    )
    if after is not None:
        query = query.where(
            sa.tuple_(Dataset.created_at, Dataset.id)
            < sa.tuple_(after.started_at, after.id)
        )
    rows = (await db.execute(query)).all()
    page = rows[:limit]
    items = [
        {
            "dataset_id": str(row.id),
            "name": row.name,
            "created_at": utc_text(row.created_at),
            "latest_revision": None
            if row.revision_id is None
            else _revision_summary(
                row.revision_id, row.revision_version, row.revision_created_at
            ),
        }
        for row in page
    ]
    last = Position(page[-1].created_at, page[-1].id) if len(rows) > limit else None
    return items, last


async def list_revisions(
    db: AsyncSession,
    project_id: UUID,
    dataset_id: UUID,
    after: Position | None,
    limit: int,
) -> tuple[list[dict], Position | None] | None:
    """Return one newest-first page of a dataset's revisions, without cases.

    None means the project has no such dataset, or expiry has hidden it.
    """
    in_window = revision_in_window(
        DatasetRevision.project_id, DatasetRevision.created_at
    )
    found = await db.scalar(
        sa.select(Dataset.id).where(
            Dataset.project_id == project_id,
            Dataset.id == dataset_id,
            sa.or_(
                revision_in_window(Dataset.project_id, Dataset.created_at),
                sa.exists().where(
                    DatasetRevision.project_id == project_id,
                    DatasetRevision.dataset_id == dataset_id,
                    in_window,
                ),
            ),
        )
    )
    if found is None:
        return None
    revision = DatasetRevision
    query = (
        sa.select(
            revision.id, revision.version, revision.created_at, revision.case_count
        )
        .where(
            revision.project_id == project_id,
            revision.dataset_id == dataset_id,
            in_window,
        )
        .order_by(revision.created_at.desc(), revision.id.desc())
        .limit(limit + 1)
    )
    if after is not None:
        query = query.where(
            sa.tuple_(revision.created_at, revision.id)
            < sa.tuple_(after.started_at, after.id)
        )
    rows = (await db.execute(query)).all()
    page = rows[:limit]
    items = [
        _revision_summary(row.id, row.version, row.created_at)
        | {"case_count": row.case_count}
        for row in page
    ]
    last = Position(page[-1].created_at, page[-1].id) if len(rows) > limit else None
    return items, last


async def _capture_texts(
    db: AsyncSession, project_id: UUID, sources: list[CaptureCase]
) -> dict[tuple[UUID, UUID, str], str]:
    if not sources:
        return {}
    if not await search_enabled(db, project_id):
        raise SourceUnavailable
    text = SpanSearchText
    scoped_source = sa.tuple_(text.trace_id, text.span_id)
    rows = await db.execute(
        sa.select(text.trace_id, text.span_id, text.field, text.body)
        .join(
            Span,
            sa.and_(
                Span.project_id == text.project_id,
                Span.span_id == text.span_id,
                Span.trace_id == text.trace_id,
            ),
        )
        .where(
            text.project_id == project_id,
            trace_is_live(text.project_id, text.trace_id),
            scoped_source.in_(
                {(case.source_trace_id, case.source_span_id) for case in sources}
            ),
        )
    )
    return {
        (trace_id, span_id, field): clean
        for trace_id, span_id, field, body in rows
        if (clean := redact_projected_text(body)) is not None
    }


async def create_revision(
    db: AsyncSession, project_id: UUID, dataset_id: UUID, payload: RevisionRequest
) -> UUID | None:
    await lock_search_project(db, project_id, shared=False)
    dataset = await db.scalar(
        sa.select(Dataset.id).where(
            Dataset.project_id == project_id, Dataset.id == dataset_id
        )
    )
    if dataset is None:
        return None
    if await db.scalar(
        sa.select(
            sa.exists().where(
                DatasetRevision.project_id == project_id,
                DatasetRevision.dataset_id == dataset_id,
                DatasetRevision.version == payload.version,
            )
        )
    ):
        raise RevisionConflict
    stored = await db.scalar(
        sa.select(sa.func.count())
        .select_from(DatasetRevision)
        .where(DatasetRevision.project_id == project_id)
    )
    if stored >= MAX_REVISIONS_PER_PROJECT:
        raise DatasetQuotaExceeded
    texts = await _capture_texts(
        db,
        project_id,
        [case for case in payload.cases if isinstance(case, CaptureCase)],
    )
    revision_id = uuid4()
    count = len(payload.cases)
    metadata, snapshots = [], []
    total_size = 0
    for position, case in enumerate(payload.cases, start=1):
        key = {
            "project_id": project_id,
            "revision_id": revision_id,
            "position": position,
        }
        row = {
            **key,
            "case_count": count,
            "provenance": case.provenance,
            "input": None,
            "expected_output": None,
            "source_trace_id": None,
            "source_span_id": None,
        }
        if isinstance(case, CaptureCase):
            trace_id, span_id = case.source_trace_id, case.source_span_id
            source_input = texts.get((trace_id, span_id, "input"))
            source_output = texts.get((trace_id, span_id, "output"))
            if source_input is None or source_output is None:
                raise SourceUnavailable
            total_size += value_size(source_input) + value_size(source_output)
            row.update(source_trace_id=trace_id, source_span_id=span_id)
            snapshots.append(
                {
                    **key,
                    "source_span_id": span_id,
                    "input": source_input,
                    "expected_output": source_output,
                }
            )
        else:
            total_size += value_size(case.input) + value_size(case.expected_output)
            row.update(
                input=sa.JSON.NULL if case.input is None else case.input,
                expected_output=sa.JSON.NULL
                if case.expected_output is None
                else case.expected_output,
            )
        if total_size > MAX_BODY_BYTES:
            raise ValueError("case values too large")
        metadata.append(row)

    created = await db.scalar(
        insert(DatasetRevision)
        .values(
            id=revision_id,
            project_id=project_id,
            dataset_id=dataset_id,
            version=payload.version,
            case_count=count,
        )
        .on_conflict_do_nothing(
            index_elements=[DatasetRevision.dataset_id, DatasetRevision.version]
        )
        .returning(DatasetRevision.id)
    )
    if created is None:
        raise RevisionConflict
    await db.execute(sa.insert(DatasetCase.__table__), metadata)
    if snapshots:
        await db.execute(sa.insert(DatasetCaptureContent.__table__), snapshots)
    return revision_id


async def read_revision(
    db: AsyncSession,
    project_id: UUID,
    dataset_id: UUID,
    revision_id: UUID,
    *,
    may_read_content: bool,
) -> dict | None:
    revision = await db.scalar(
        sa.select(DatasetRevision).where(
            DatasetRevision.project_id == project_id,
            DatasetRevision.dataset_id == dataset_id,
            DatasetRevision.id == revision_id,
            revision_in_window(DatasetRevision.project_id, DatasetRevision.created_at),
        )
    )
    if revision is None:
        return None

    capture = DatasetCaptureContent
    case = DatasetCase
    read_content = may_read_content and await search_enabled(db, project_id)
    rows = await db.execute(
        sa.select(
            case,
            capture.position.is_not(None).label("available"),
            (capture.input if read_content else sa.null()).label("captured_input"),
            (capture.expected_output if read_content else sa.null()).label(
                "captured_output"
            ),
        )
        .outerjoin(
            capture,
            sa.and_(
                capture.project_id == case.project_id,
                capture.revision_id == case.revision_id,
                capture.position == case.position,
                trace_is_live(case.project_id, case.source_trace_id),
            ),
        )
        .where(case.project_id == project_id, case.revision_id == revision_id)
        .order_by(case.position)
    )
    cases = []
    for item, available, captured_input, captured_output in rows:
        result = {"position": item.position, "provenance": item.provenance}
        if item.provenance == "synthetic":
            result.update(input=item.input, expected_output=item.expected_output)
        else:
            result.update(
                source_trace_id=str(item.source_trace_id),
                source_span_id=str(item.source_span_id),
                lineage_status="available" if available else "tombstoned",
            )
            if read_content and available:
                result.update(input=captured_input, expected_output=captured_output)
        cases.append(result)
    return {
        "dataset_id": str(dataset_id),
        "revision_id": str(revision_id),
        "version": revision.version,
        "created_at": utc_text(revision.created_at),
        "cases": cases,
    }
