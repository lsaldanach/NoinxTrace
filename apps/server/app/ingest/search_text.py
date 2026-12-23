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

MAX_BODY_CHARS = 16_384
FIELDS = ("input", "output")
_SEARCHABLE_STATES = frozenset({"captured", "truncated"})
# A value is skipped when its nearest object key, casefolded with ``_`` and ``-``
# removed, contains one of these words ("Api-Key", "session_id", "x_AUTH_token").
# This over-blocks on purpose: "author" contains "auth".
_SENSITIVE_KEYS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "authorization",
    "auth",
    "cookie",
    "credential",
    "privatekey",
    "sessionid",
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MASK_PLACEHOLDER = re.compile(r"\[masked\]", re.IGNORECASE)
# A second, server-side filter. Masking happens in the SDK and free text can
# still carry credentials, so obvious credential shapes are dropped whole. This
# lowers risk and is not a guarantee: the opt-in remains the real control.
_CREDENTIAL = re.compile(
    r"""
    \bnxt_[0-9a-f]{32}_\S+
    | \bsk-[A-Za-z0-9_-]{16,}
    | \bbearer\s+[A-Za-z0-9._~+/=-]{16,}
    | -----BEGIN\ [A-Z\ ]*PRIVATE\ KEY
    # Check for a word-boundary eyJ only once per base64url run.
    | (?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?\beyJ[A-Za-z0-9_-]{8})
      [A-Za-z0-9_-]++\.[A-Za-z0-9_-]{8,}+\.[A-Za-z0-9_-]{8,}
    | \bAKIA[0-9A-Z]{16}\b
    | \b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}
    | \bgithub_pat_[A-Za-z0-9_]{20,}
    | \bxox[abprs]-[A-Za-z0-9-]{10,}
    | \b[sr]k_(?:live|test)_[A-Za-z0-9]{8,}
    | \bAIza[0-9A-Za-z_-]{35}
    # Check for a valid scheme start once per run of scheme characters.
    | (?<![a-z0-9+.-])(?=[a-z0-9+.-]*?\b[a-z])
      [a-z0-9+.-]++://[^\s/:@]+:[^\s/@]+@
    | \bbasic\s+(?=(?-i:[A-Za-z0-9+/]*(?:[0-9+/]|[a-z][A-Z])))[A-Za-z0-9+/]{12,}={0,2}
    # The optional quote covers JSON keys, also inside an escaped string.
    | (?:password|passwd|secret|api[_-]?key|token)(?:\\{0,4}["'])?\s*[:=]\s*\S{6,}
    """,
    re.IGNORECASE | re.VERBOSE,
)


class SearchEncrypted(Exception):
    """Text search is not available for a project with capture encryption."""


def _sensitive_key(key: str) -> bool:
    folded = key.casefold().replace("_", "").replace("-", "")
    return any(word in folded for word in _SENSITIVE_KEYS)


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
        if not text or _CREDENTIAL.search(text):
            continue
        parts.append(text)
        size += len(text) + 1
        if size > MAX_BODY_CHARS:
            break
    body = " ".join(parts)[:MAX_BODY_CHARS].strip()
    return body or None


def has_credential_shape(text: str) -> bool:
    """Report whether the text contains an obvious credential shape."""
    return _CREDENTIAL.search(text) is not None


def redact_projected_text(body: str) -> str | None:
    """Drop SDK masked placeholders and recheck the complete, flattened field."""
    body = _MASK_PLACEHOLDER.sub(" ", body)
    body = " ".join(_CONTROL.sub(" ", body).split())
    return body if body and _CREDENTIAL.search(body) is None else None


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
