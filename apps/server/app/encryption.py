"""Per-project capture encryption: keys, reads, activation and rotation.

Ingestion calls ``project_keys`` and ``spend``. Everything that creates, rewraps
or deletes a key runs as the schema owner; the runtime role can only read
wrapped keys and advance their use counter.
"""

import json
import os
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.crypto import (
    DATA_PURPOSE,
    FINGERPRINT_PURPOSE,
    KEY_BYTES,
    MAX_KEY_USES,
    CryptoError,
    KeyRing,
    keyed_fingerprint,
    seal,
    unseal,
)
from app.db.models import (
    DatasetCaptureContent,
    EvalRunOutput,
    Project,
    ProjectKey,
    ReplayResult,
    Span,
    SpanSearchText,
)
from app.ingest.search_text import lock_search_project
from app.lifecycle_scope import trace_is_live

COLUMNS = ("input", "output")
MAX_BATCH_SIZE = 100
_STATES = ("captured", "truncated", "masked", "omitted")

Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class ProjectKeys:
    """The unwrapped keys a project writes with."""

    key_id: UUID
    data: bytes = field(repr=False)
    fingerprint: bytes = field(repr=False)

    def seal(
        self,
        value: object,
        project_id: UUID,
        trace_id: UUID,
        span_id: UUID,
        column: str,
    ) -> bytes:
        plaintext = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return seal(
            self.data,
            plaintext.encode("utf-8"),
            key_id=self.key_id,
            project_id=project_id,
            trace_id=trace_id,
            span_id=span_id,
            column=column,
        )

    def keyed(self, digest: bytes) -> bytes:
        return keyed_fingerprint(self.fingerprint, digest)


def _unwrap(ring: KeyRing | None, row: ProjectKey) -> bytes:
    if ring is None:
        raise CryptoError("This project is encrypted and no operator key is configured")
    return ring.unwrap(
        row.project_id, row.id, row.purpose, row.kek_id, row.nonce, row.wrapped
    )


async def project_keys(
    db: AsyncSession, ring: KeyRing | None, project_id: UUID, key_id: UUID
) -> ProjectKeys:
    """Unwrap the active data key and the fingerprint key, or fail closed."""
    rows = list(
        await db.scalars(
            sa.select(ProjectKey).where(
                ProjectKey.project_id == project_id,
                sa.or_(
                    ProjectKey.id == key_id, ProjectKey.purpose == FINGERPRINT_PURPOSE
                ),
            )
        )
    )
    by_purpose = {row.purpose: row for row in rows}
    if by_purpose.keys() != {DATA_PURPOSE, FINGERPRINT_PURPOSE}:
        raise CryptoError("A project key is missing")
    return ProjectKeys(
        key_id,
        _unwrap(ring, by_purpose[DATA_PURPOSE]),
        _unwrap(ring, by_purpose[FINGERPRINT_PURPOSE]),
    )


async def spend(db: AsyncSession, project_id: UUID, key_id: UUID, uses: int) -> None:
    """Count encryptions against a data key and refuse to pass the limit."""
    if not uses:
        return
    counted = await db.scalar(
        sa.update(ProjectKey)
        .where(
            ProjectKey.project_id == project_id,
            ProjectKey.id == key_id,
            ProjectKey.uses <= MAX_KEY_USES - uses,
        )
        .values(uses=ProjectKey.uses + uses)
        .returning(ProjectKey.id)
    )
    if counted is None:
        raise CryptoError("The data key reached its use limit; rotate it")


async def read_capture(
    db: AsyncSession,
    ring: KeyRing | None,
    project_id: UUID,
    span_id: UUID,
    column: str,
) -> dict | None:
    """Decrypt one retained capture of a live span, or None if none is retained.

    Only the sealed column is a source: the plaintext column never stands in.
    No HTTP route exposes the result.
    """
    if column not in COLUMNS:
        raise ValueError("Unknown capture column")
    sealed = getattr(Span, f"{column}_sealed")
    key_column = getattr(Span, f"{column}_key_id")
    # One statement, so a rotation cannot delete the key between two reads.
    row = (
        await db.execute(
            sa.select(Span.trace_id, sealed, ProjectKey)
            .outerjoin(
                ProjectKey,
                sa.and_(
                    ProjectKey.project_id == Span.project_id,
                    ProjectKey.id == key_column,
                ),
            )
            .where(
                Span.project_id == project_id,
                Span.span_id == span_id,
                trace_is_live(Span.project_id, Span.trace_id),
            )
            # A session that read before a rewrap must not reuse the old key.
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None or row[1] is None:
        return None
    trace_id, blob, key = row
    if key is None:
        raise CryptoError("A project key is missing")
    key_id = key.id
    return json.loads(
        unseal(
            _unwrap(ring, key),
            blob,
            key_id=key_id,
            project_id=project_id,
            trace_id=trace_id,
            span_id=span_id,
            column=column,
        )
    )


async def _lock(db: AsyncSession, project_id: UUID) -> Project:
    await db.execute(sa.text("SET LOCAL statement_timeout = '30s'"))
    await lock_search_project(db, project_id, shared=False)
    project = await db.get(Project, project_id)
    if project is None:
        raise ValueError("No such project")
    return project


def _new_key(ring: KeyRing, project_id: UUID, purpose: str) -> ProjectKey:
    key_id = uuid4()
    kek_id, nonce, wrapped = ring.wrap(
        project_id, key_id, purpose, os.urandom(KEY_BYTES)
    )
    return ProjectKey(
        project_id=project_id,
        id=key_id,
        purpose=purpose,
        kek_id=kek_id,
        nonce=nonce,
        wrapped=wrapped,
    )


def _plaintext(column) -> sa.ColumnElement[bool]:
    """True while a capture column holds anything beyond a known state."""
    return sa.and_(
        column.is_not(None),
        sa.or_(
            column.op("-")(sa.literal("state", sa.Text)) != sa.text("'{}'::jsonb"),
            sa.func.coalesce(column.op("->>")("state"), "").not_in(_STATES),
        ),
    )


def _unprotected() -> sa.ColumnElement[bool]:
    return sa.or_(
        sa.and_(Span.ingest_fingerprint.is_not(None), ~Span.fingerprint_keyed),
        _plaintext(Span.input),
        _plaintext(Span.output),
    )


# Plaintext copies of captured text, in deletion order: captured cases go before
# the search rows they reference, so no single batch cascades through them.
_COPIES = (
    (DatasetCaptureContent, ("revision_id", "position")),
    (ReplayResult, ("job_id",)),
    (SpanSearchText, ("span_id", "field")),
)


async def derived_copies(
    sessions: Sessions, project_id: UUID
) -> tuple[str | None, dict[str, int]]:
    """Return the encryption state and how much activation would delete."""
    async with sessions() as db:
        project = await db.get(Project, project_id)
        if project is None:
            raise ValueError("No such project")
        counts = {}
        for label, table, extra in (
            ("search text rows", SpanSearchText, ()),
            ("replay results", ReplayResult, ()),
            ("captured dataset cases", DatasetCaptureContent, ()),
            (
                "evaluation outputs of captured cases",
                EvalRunOutput,
                (EvalRunOutput.capture_revision_id.is_not(None),),
            ),
        ):
            counts[label] = await db.scalar(
                sa.select(sa.func.count())
                .select_from(table)
                .where(table.project_id == project_id, *extra)
            )
        return project.encryption_state, counts


async def _purge_batch(db: AsyncSession, project_id: UUID, limit: int) -> int:
    """Delete up to ``limit`` plaintext copies of one kind."""
    for table, names in _COPIES:
        key = [getattr(table, name) for name in names]
        chosen = sa.select(*key).where(table.project_id == project_id).limit(limit)
        result = await db.execute(
            sa.delete(table)
            .where(table.project_id == project_id, sa.tuple_(*key).in_(chosen))
            .execution_options(synchronize_session=False)
        )
        if result.rowcount:
            return result.rowcount
    return 0


async def _begin_activation(sessions: Sessions, ring: KeyRing, project_id: UUID) -> str:
    async with sessions() as db, db.begin():
        project = await _lock(db, project_id)
        if project.encryption_state is not None:
            # Proves the configured keys before touching any more data.
            await project_keys(db, ring, project_id, project.encryption_key_id)
            return project.encryption_state
        data = _new_key(ring, project_id, DATA_PURPOSE)
        db.add_all([data, _new_key(ring, project_id, FINGERPRINT_PURPOSE)])
        # From this commit on, ingestion seals and, with search off, nothing
        # creates a plaintext copy. The existing ones are deleted in batches.
        project.search_text_enabled = False
        project.encryption_key_id = data.id
        project.encryption_state = "activating"
    return "activating"


async def _seal_batch(
    sessions: Sessions,
    ring: KeyRing,
    project_id: UUID,
    after: UUID | None,
    limit: int,
) -> tuple[int, UUID | None]:
    async with sessions() as db, db.begin():
        project = await _lock(db, project_id)
        keys = await project_keys(db, ring, project_id, project.encryption_key_id)
        query = sa.select(Span).where(Span.project_id == project_id, _unprotected())
        if after is not None:
            query = query.where(Span.span_id > after)
        spans = list(await db.scalars(query.order_by(Span.span_id).limit(limit)))
        uses = 0
        for span in spans:
            for column in COLUMNS:
                value = getattr(span, column)
                if value is None:
                    continue
                state = value.get("state")
                if value.keys() <= {"state"} and state in _STATES:
                    continue
                sealed = keys.seal(
                    value, project_id, span.trace_id, span.span_id, column
                )
                setattr(span, f"{column}_sealed", sealed)
                setattr(span, f"{column}_key_id", keys.key_id)
                setattr(
                    span,
                    column,
                    {"state": state if state in _STATES else "masked"},
                )
                uses += 1
            if span.ingest_fingerprint is not None and not span.fingerprint_keyed:
                span.ingest_fingerprint = keys.keyed(span.ingest_fingerprint)
                span.fingerprint_keyed = True
        await spend(db, project_id, keys.key_id, uses)
        return len(spans), spans[-1].span_id if spans else None


async def encrypt_project(
    sessions: Sessions,
    ring: KeyRing,
    project_id: UUID,
    *,
    batch_size: int = 50,
    batches: int = 10_000,
) -> tuple[int, bool]:
    """Start or resume activation. Returns spans converted and whether active.

    Each batch deletes plaintext copies or, once none is left, seals spans.
    Running it on an active project seals what an older version wrote.
    """
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError("Invalid batch size")
    await _begin_activation(sessions, ring, project_id)
    total, after = 0, None
    for _ in range(batches):
        async with sessions() as db, db.begin():
            await _lock(db, project_id)
            if await _purge_batch(db, project_id, batch_size):
                continue
        count, after = await _seal_batch(sessions, ring, project_id, after, batch_size)
        total += count
        if count:
            continue
        async with sessions() as db, db.begin():
            project = await _lock(db, project_id)
            remaining = await db.scalar(
                sa.select(
                    sa.or_(
                        sa.exists().where(
                            Span.project_id == project_id, _unprotected()
                        ),
                        *(
                            sa.exists().where(table.project_id == project_id)
                            for table, _ in _COPIES
                        ),
                    )
                )
            )
            if not remaining:
                project.encryption_state = "active"
                return total, True
    return total, False


async def _start_rotation(sessions: Sessions, ring: KeyRing, project_id: UUID):
    async with sessions() as db, db.begin():
        project = await _lock(db, project_id)
        if project.encryption_state != "active":
            raise ValueError("Encryption is not active for this project")
        await project_keys(db, ring, project_id, project.encryption_key_id)
        older = await db.scalar(
            sa.select(
                sa.exists().where(
                    ProjectKey.project_id == project_id,
                    ProjectKey.purpose == DATA_PURPOSE,
                    ProjectKey.id != project.encryption_key_id,
                )
            )
        )
        # An older key means an interrupted rotation: finish it before another.
        if not older:
            data = _new_key(ring, project_id, DATA_PURPOSE)
            db.add(data)
            project.encryption_key_id = data.id


async def _reseal_batch(
    sessions: Sessions,
    ring: KeyRing,
    project_id: UUID,
    after: UUID | None,
    limit: int,
) -> tuple[int, UUID | None]:
    async with sessions() as db, db.begin():
        project = await _lock(db, project_id)
        keys = await project_keys(db, ring, project_id, project.encryption_key_id)
        query = sa.select(Span).where(
            Span.project_id == project_id,
            sa.or_(Span.input_key_id != keys.key_id, Span.output_key_id != keys.key_id),
        )
        if after is not None:
            query = query.where(Span.span_id > after)
        spans = list(await db.scalars(query.order_by(Span.span_id).limit(limit)))
        older: dict[UUID, bytes] = {}
        uses = 0
        for span in spans:
            for column in COLUMNS:
                key_id = getattr(span, f"{column}_key_id")
                if key_id is None or key_id == keys.key_id:
                    continue
                if key_id not in older:
                    row = await db.get(ProjectKey, (project_id, key_id))
                    older[key_id] = _unwrap(ring, row)
                context = {
                    "project_id": project_id,
                    "trace_id": span.trace_id,
                    "span_id": span.span_id,
                    "column": column,
                }
                plaintext = unseal(
                    older[key_id],
                    getattr(span, f"{column}_sealed"),
                    key_id=key_id,
                    **context,
                )
                setattr(
                    span,
                    f"{column}_sealed",
                    seal(keys.data, plaintext, key_id=keys.key_id, **context),
                )
                setattr(span, f"{column}_key_id", keys.key_id)
                uses += 1
        await spend(db, project_id, keys.key_id, uses)
        return len(spans), spans[-1].span_id if spans else None


async def rotate_data_key(
    sessions: Sessions,
    ring: KeyRing,
    project_id: UUID,
    *,
    batch_size: int = 50,
    batches: int = 10_000,
) -> tuple[int, bool]:
    """Start or resume a data key rotation. Returns spans rewritten and done."""
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError("Invalid batch size")
    await _start_rotation(sessions, ring, project_id)
    total, after = 0, None
    for _ in range(batches):
        count, after = await _reseal_batch(
            sessions, ring, project_id, after, batch_size
        )
        total += count
        if count:
            continue
        async with sessions() as db, db.begin():
            project = await _lock(db, project_id)
            # The foreign keys of spans refuse this while a value uses the key.
            await db.execute(
                sa.delete(ProjectKey).where(
                    ProjectKey.project_id == project_id,
                    ProjectKey.purpose == DATA_PURPOSE,
                    ProjectKey.id != project.encryption_key_id,
                )
            )
        return total, True
    return total, False


async def rewrap_keys(sessions: Sessions, ring: KeyRing) -> int:
    """Rewrap every data and fingerprint key under the current operator key."""
    async with sessions() as db:
        projects = list(
            await db.scalars(
                sa.select(ProjectKey.project_id)
                .where(ProjectKey.kek_id != ring.current)
                .distinct()
            )
        )
    total = 0
    for project_id in projects:
        async with sessions() as db, db.begin():
            await _lock(db, project_id)
            rows = await db.scalars(
                sa.select(ProjectKey).where(
                    ProjectKey.project_id == project_id,
                    ProjectKey.kek_id != ring.current,
                )
            )
            for row in rows:
                row.kek_id, row.nonce, row.wrapped = ring.wrap(
                    project_id, row.id, row.purpose, _unwrap(ring, row)
                )
                total += 1
    return total


async def encryption_status(sessions: Sessions) -> list[tuple]:
    """Return (project, state, operator key ID, data keys, fingerprint keys,
    unprotected spans).
    """
    async with sessions() as db:
        rows = await db.execute(
            sa.select(
                Project.id,
                Project.encryption_state,
                ProjectKey.kek_id,
                sa.func.count().filter(ProjectKey.purpose == DATA_PURPOSE),
                sa.func.count().filter(ProjectKey.purpose == FINGERPRINT_PURPOSE),
            )
            .join(ProjectKey, ProjectKey.project_id == Project.id)
            .group_by(Project.id, ProjectKey.kek_id)
            .order_by(Project.id, ProjectKey.kek_id)
        )
        rows = rows.all()
        unprotected = {
            project_id: await db.scalar(
                sa.select(sa.func.count())
                .select_from(Span)
                .where(Span.project_id == project_id, _unprotected())
            )
            for project_id in {row.id for row in rows}
        }
        return [(*row, unprotected[row.id]) for row in rows]
