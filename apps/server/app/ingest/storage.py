"""Commit project-scoped spans and their trace aggregates as one unit of work."""

import json
import logging
from collections import defaultdict
from hashlib import sha256
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.crypto import CryptoError, KeyRing
from app.core.metrics import Metrics
from app.db.models import DeletedSpan, Project, Span, Trace, TraceDeletion
from app.encryption import COLUMNS, ProjectKeys, project_keys, spend
from app.ingest.errors import IngestError
from app.ingest.search_text import lock_search_project, record_search_text
from app.ingest.validation import Batch, started_at
from app.pricing import record_estimates

logger = logging.getLogger(__name__)


def _normalize_numbers(value):
    if isinstance(value, dict):
        return {key: _normalize_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_numbers(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def span_fingerprint(span: dict[str, Any]) -> bytes:
    # Use the complete submitted span before applying the storage policy.
    canonical = json.dumps(
        _normalize_numbers(span),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha256(canonical.encode("utf-8")).digest()


def _stored_capture(capture: dict | None) -> dict | None:
    if capture is None:
        return None
    state = capture["state"] if "value" not in capture else "masked"
    return {"state": state}


def _span_row(project_id: UUID, span: dict, fingerprint: bytes) -> dict:
    # Default to metadata only. Telemetry values have no server-side allowlist.
    usage = span.get("usage", {})
    events = span.get("events")
    parent = span["parent_span_id"]
    return {
        "project_id": project_id,
        "span_id": UUID(span["span_id"]),
        "trace_id": UUID(span["trace_id"]),
        "parent_span_id": UUID(parent) if parent is not None else None,
        "name": span["name"],
        "kind": span["kind"],
        "status": span["status"],
        "started_at": started_at(span["started_at"]),
        "duration_ns": span["duration_ns"],
        "provider": span.get("provider"),
        "model": span.get("model"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "events": (
            [
                {"name": event["name"], "offset_ns": event["offset_ns"]}
                for event in events
            ]
            if events is not None
            else None
        ),
        "input": _stored_capture(span.get("input")),
        "output": _stored_capture(span.get("output")),
        "error": span.get("error"),
        "capture_policy_version": span["capture_policy_version"],
        "ingest_fingerprint": fingerprint,
    }


async def _lock_project(db: AsyncSession, project_id: UUID) -> UUID | None:
    """Lock the project and return its data key ID, if it is encrypted."""
    # Retention and deletion hold this lock exclusively. A caller keeps an
    # ingest slot while it waits, so give up and let the client retry. Only
    # this wait is bounded.
    await db.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
    await lock_search_project(db, project_id, shared=True)
    await db.execute(sa.text("SET LOCAL lock_timeout TO DEFAULT"))
    # Read under the lock, which orders it against activation and rotation.
    return await db.scalar(
        sa.select(Project.encryption_key_id).where(Project.id == project_id)
    )


async def _lock_trace(
    db: AsyncSession, project_id: UUID, trace_id: UUID, start
) -> None:
    created = await db.scalar(
        insert(Trace)
        .values(project_id=project_id, trace_id=trace_id, started_at=start)
        .on_conflict_do_nothing(index_elements=[Trace.project_id, Trace.trace_id])
        .returning(Trace.trace_id)
    )
    if created is None:
        await db.execute(
            sa.select(Trace.trace_id)
            .where(Trace.project_id == project_id, Trace.trace_id == trace_id)
            .with_for_update()
        )


def _protect(
    keys: ProjectKeys, project_id: UUID, rows: dict[UUID, dict], submitted: dict
) -> int:
    """Seal submitted capture values and key the fingerprints. Returns the seals.

    The plaintext columns keep the state alone, as for every project.
    """
    sealed = 0
    for span_id, row in rows.items():
        row["ingest_fingerprint"] = keys.keyed(row["ingest_fingerprint"])
        row["fingerprint_keyed"] = True
        for column in COLUMNS:
            capture = submitted[span_id].get(column)
            present = capture is not None and "value" in capture
            row[f"{column}_sealed"] = (
                keys.seal(capture, project_id, row["trace_id"], span_id, column)
                if present
                else None
            )
            row[f"{column}_key_id"] = keys.key_id if present else None
            sealed += present
    return sealed


async def _insert_spans(
    db: AsyncSession, project_id: UUID, rows: dict[UUID, dict]
) -> tuple[set[UUID], dict[UUID, bytes | None]]:
    accepted = set(
        await db.scalars(
            insert(Span)
            .values([rows[span_id] for span_id in sorted(rows)])
            .on_conflict_do_nothing(index_elements=[Span.project_id, Span.span_id])
            .returning(Span.span_id)
        )
    )
    fingerprints = {
        span_id: rows[span_id]["ingest_fingerprint"] for span_id in accepted
    }
    existing_ids = rows.keys() - accepted
    if existing_ids:
        # An INSERT can see a competing commit through its unique index before
        # its statement snapshot can read the new row. Read in a new statement.
        result = await db.execute(
            sa.select(Span.span_id, Span.ingest_fingerprint).where(
                Span.project_id == project_id, Span.span_id.in_(existing_ids)
            )
        )
        fingerprints.update(result.tuples().all())
    if fingerprints.keys() != rows.keys():
        raise IngestError(503, "temporarily_unavailable")
    return accepted, fingerprints


async def _update_traces(
    db: AsyncSession, project_id: UUID, inserted: list[dict]
) -> None:
    by_trace = defaultdict(list)
    for row in inserted:
        by_trace[row["trace_id"]].append(row)
    for trace_id, rows in sorted(by_trace.items()):
        await db.execute(
            sa.update(Trace)
            .where(Trace.project_id == project_id, Trace.trace_id == trace_id)
            .values(
                started_at=sa.func.least(
                    Trace.started_at, min(row["started_at"] for row in rows)
                ),
                span_count=Trace.span_count + len(rows),
                error_count=Trace.error_count
                + sum(row["status"] == "error" for row in rows),
                input_tokens=Trace.input_tokens
                + sum(row["input_tokens"] or 0 for row in rows),
                output_tokens=Trace.output_tokens
                + sum(row["output_tokens"] or 0 for row in rows),
                updated_at=sa.func.clock_timestamp(),
            )
        )


async def _deleted_spans(
    db: AsyncSession, project_id: UUID, rows: dict[UUID, dict]
) -> set[UUID]:
    """Return the submitted spans that deletion or expiry no longer lets in."""
    trace_ids = {row["trace_id"] for row in rows.values()}
    cutoff, traces, spans = (
        await db.execute(
            sa.select(
                sa.select(Project.ingest_before)
                .where(Project.id == project_id)
                .scalar_subquery(),
                sa.func.array(
                    sa.select(TraceDeletion.trace_id)
                    .where(
                        TraceDeletion.project_id == project_id,
                        TraceDeletion.trace_id.in_(trace_ids),
                    )
                    .scalar_subquery()
                ),
                sa.func.array(
                    sa.select(DeletedSpan.span_id)
                    .where(
                        DeletedSpan.project_id == project_id,
                        DeletedSpan.span_id.in_(rows),
                    )
                    .scalar_subquery()
                ),
            )
        )
    ).one()
    traces, spans = set(traces), set(spans)
    return {
        span_id
        for span_id, row in rows.items()
        if row["trace_id"] in traces
        or span_id in spans
        or (cutoff is not None and row["started_at"] < cutoff)
    }


async def commit_batch(
    sessions: async_sessionmaker[AsyncSession],
    project_id: UUID,
    batch: Batch,
    metrics: Metrics | None = None,
    keyring: KeyRing | None = None,
) -> dict[str, str | int]:
    try:
        return await _commit_batch(sessions, project_id, batch, metrics, keyring)
    except CryptoError as error:
        # An encrypted project never falls back to plaintext. The message names
        # the problem only, never a key or a value.
        logger.error("Ingestion refused: %s", error)
        raise IngestError(503, "temporarily_unavailable") from None


async def _commit_batch(
    sessions: async_sessionmaker[AsyncSession],
    project_id: UUID,
    batch: Batch,
    metrics: Metrics | None,
    keyring: KeyRing | None,
) -> dict[str, str | int]:
    rows = {}
    submitted = {}
    entries = []
    for span in batch.spans:
        span_id = UUID(span["span_id"])
        fingerprint = span_fingerprint(span)
        entries.append((span_id, fingerprint))
        if span_id not in rows:
            rows[span_id] = _span_row(project_id, span, fingerprint)
            submitted[span_id] = span
    # Kept apart from rows so that a discarded ID repeated with other content
    # in the same batch is still a conflict.
    digests = {span_id: row["ingest_fingerprint"] for span_id, row in rows.items()}

    async with sessions() as db, db.begin():
        # Lifecycle marking and ingestion must linearize before any trace or
        # span row is touched, including batches with metadata-only spans.
        key_id = await _lock_project(db, project_id)
        # Deleted and expired spans are acknowledged and discarded: rejecting
        # the batch would also lose the live spans delivered with them.
        dropped = await _deleted_spans(db, project_id, rows)
        keys = (
            await project_keys(db, keyring, project_id, key_id)
            if key_id is not None
            else None
        )
        for span_id in dropped:
            del rows[span_id]
        trace_starts = {}
        for row in rows.values():
            trace_id, start = row["trace_id"], row["started_at"]
            trace_starts[trace_id] = min(start, trace_starts.get(trace_id, start))
        # Take trace locks before touching span uniqueness, in a common order.
        for trace_id, start in sorted(trace_starts.items()):
            await _lock_trace(db, project_id, trace_id, start)
        sealed = _protect(keys, project_id, rows, submitted) if keys else 0
        accepted, fingerprints = (
            await _insert_spans(db, project_id, rows) if rows else (set(), {})
        )
        # Rows written before activation reached them still hold plain digests.
        keyed = (
            set(
                await db.scalars(
                    sa.select(Span.span_id).where(
                        Span.project_id == project_id,
                        Span.span_id.in_(fingerprints.keys()),
                        Span.fingerprint_keyed,
                    )
                )
            )
            if keys and fingerprints
            else set()
        )
        for index, (span_id, fingerprint) in enumerate(entries):
            # A discarded span has no row: compare it with this batch alone.
            stored = fingerprints.get(span_id, digests[span_id])
            if span_id in keyed:
                fingerprint = keys.keyed(fingerprint)
            if stored != fingerprint:
                raise IngestError(409, "span_conflict", f"/spans/{index}")
        inserted = [rows[span_id] for span_id in accepted]
        # The submitted value is dropped from the span row. Only an opted-in
        # project keeps its permitted text, in the search projection.
        await record_search_text(
            db,
            project_id,
            (
                (span_id, row["trace_id"], row["started_at"], submitted[span_id])
                for span_id, row in rows.items()
                if span_id in accepted
            ),
        )
        await record_estimates(
            db,
            project_id,
            [row["span_id"] for row in inserted if row["kind"] == "model"],
        )
        await _update_traces(db, project_id, inserted)
        if keys:
            # Last, so the key row stays locked only until the commit.
            await spend(db, project_id, keys.key_id, sealed)

    # The response counts these as duplicates; only this tells them apart.
    if metrics is not None and dropped:
        metrics.discarded(sum(span_id in dropped for span_id, _ in entries))
    return {
        "batch_id": batch.batch_id,
        "accepted": len(accepted),
        "duplicates": len(entries) - len(accepted),
    }
