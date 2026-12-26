"""Maintain the permitted text projection that trace search reads.

Only a project that opted in gets rows. Only a capture that arrived with its
value (``captured`` or ``truncated``) contributes text. A masked or omitted
capture, a missing envelope and any string that looks like a credential never
reach the projection. A string is also dropped when its nearest object key names
a credential (``password``, ``token``, ``authorization`` and the like). The span itself
stores metadata only. Purging the projection also purges dependent dataset text.
"""

import re
from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Project, SpanSearchText
from app.ingest.credentials import _sensitive_key, has_credential_shape

MAX_BODY_CHARS = 16_384
FIELDS = ("input", "output")
_SEARCHABLE_STATES = frozenset({"captured", "truncated"})
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MASK_PLACEHOLDER = re.compile(r"\[masked\]", re.IGNORECASE)


class SearchEncrypted(Exception):
    """Text search is not available for a project with capture encryption."""


def _strings(value) -> Iterable[tuple[str | None, str]]:
    """Yield ``(key, text)`` pairs in document order.

    ``key`` is the nearest enclosing object key, or None at the top level. Below
    a sensitive key the sensitive key is carried down, so nested values and list
    items cannot shed it. Object keys themselves are never yielded as text.
    """
    pending: list[tuple[str | None, object]] = [(None, value)]
    while pending:
        key, item = pending.pop()
        if isinstance(item, str):
            yield key, item
        elif isinstance(item, dict):
            inherited = key is not None and _sensitive_key(key)
            pending.extend(
                (key if inherited else str(name), child)
                for name, child in reversed(list(item.items()))
            )
        elif isinstance(item, list):
            pending.extend((key, child) for child in reversed(item))


def extract_text(capture: object) -> str | None:
    """Return the searchable text of a capture envelope, or None."""
    if (
        not isinstance(capture, dict)
        or capture.get("state") not in _SEARCHABLE_STATES
        or "value" not in capture
    ):
        return None
    parts: list[str] = []
    size = 0
    for key, text in _strings(capture["value"]):
        if key is not None and _sensitive_key(key):
            continue
        text = " ".join(_CONTROL.sub(" ", text).split())
        if not text or has_credential_shape(text):
            continue
        parts.append(text)
        size += len(text) + 1
        if size > MAX_BODY_CHARS:
            break
    body = " ".join(parts)[:MAX_BODY_CHARS].strip()
    return body or None


def redact_projected_text(body: str) -> str | None:
    """Drop SDK masked placeholders and recheck the complete, flattened field."""
    body = _MASK_PLACEHOLDER.sub(" ", body)
    body = " ".join(_CONTROL.sub(" ", body).split())
    return body if body and not has_credential_shape(body) else None


def _may_have_text(span: dict) -> bool:
    return any(
        isinstance(capture := span.get(field), dict)
        and capture.get("state") in _SEARCHABLE_STATES
        and "value" in capture
        for field in FIELDS
    )


def search_rows(
    project_id: UUID, spans: Iterable[tuple[UUID, UUID, datetime, dict]]
) -> list[dict]:
    """Build projection rows from (span_id, trace_id, started_at, submitted span)."""
    rows = []
    for span_id, trace_id, started_at, span in spans:
        for field in FIELDS:
            body = extract_text(span.get(field))
            if body is not None:
                rows.append(
                    {
                        "project_id": project_id,
                        "span_id": span_id,
                        "field": field,
                        "trace_id": trace_id,
                        "started_at": started_at,
                        "body": body,
                    }
                )
    return rows


async def lock_search_project(
    db: AsyncSession, project_id: UUID, *, shared: bool
) -> None:
    # Ingestion shares the lock; turning search off holds it exclusively. A write
    # that began before the switch finishes first, and a later one sees the flag.
    lock = (
        sa.func.pg_advisory_xact_lock_shared
        if shared
        else sa.func.pg_advisory_xact_lock
    )
    await db.execute(
        sa.select(lock(sa.func.hashtextextended(f"search-text:{project_id}", 0)))
    )


async def record_search_text(
    db: AsyncSession,
    project_id: UUID,
    spans: Iterable[tuple[UUID, UUID, datetime, dict]],
):
    """Insert projection rows for new spans when the project opted in.

    The opt-in is checked first. A project that has not opted in never has its
    text extracted, so no text is even transiently processed for it.
    """
    # Look at the capture state only, never at a value. Spans whose captures were
    # masked or omitted (the default policy) cost neither a lock nor a query.
    spans = [item for item in spans if _may_have_text(item[3])]
    if not spans:
        return
    await lock_search_project(db, project_id, shared=True)
    enabled = await db.scalar(
        sa.select(Project.search_text_enabled).where(Project.id == project_id)
    )
    if enabled is not True:
        return
    rows = search_rows(project_id, spans)
    if not rows:
        return
    await db.execute(
        insert(SpanSearchText)
        .values(rows)
        .on_conflict_do_nothing(
            index_elements=[
                SpanSearchText.project_id,
                SpanSearchText.span_id,
                SpanSearchText.field,
            ]
        )
    )


async def set_search_enabled(
    sessions: async_sessionmaker[AsyncSession], project_id: UUID, enabled: bool
) -> bool:
    """Switch search for a project. Turning it off deletes every projected row.

    Returns False for an unknown project. An encrypted project cannot enable it:
    the projection is plaintext, so ``SearchEncrypted`` is raised. Run it as the
    schema owner: the runtime role cannot update projects or delete projection
    rows.
    """
    async with sessions() as db, db.begin():
        await lock_search_project(db, project_id, shared=False)
        if enabled and await db.scalar(
            sa.select(Project.encryption_state).where(Project.id == project_id)
        ):
            raise SearchEncrypted
        found = await db.scalar(
            sa.update(Project)
            .where(Project.id == project_id)
            .values(search_text_enabled=enabled)
            .returning(Project.id)
        )
        if found is None:
            return False
        if not enabled:
            await db.execute(
                sa.delete(SpanSearchText).where(SpanSearchText.project_id == project_id)
            )
    return True
