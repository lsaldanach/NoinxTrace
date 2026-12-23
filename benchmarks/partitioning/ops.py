"""Ingest and retention transactions over one asyncpg connection.

They follow ``app/ingest/storage.py`` and ``app/retention.py``: a per-project
lifecycle lock, the boundary and marker check, insert-or-compare deduplication
and short deletion batches that write markers first.
"""

import time
from datetime import timedelta
from uuid import UUID

from benchmarks.partitioning import generator, schema

BATCH = 100  # spans per ingest request and rows per retention transaction

_FIELDS = (
    "span_id",
    "trace_id",
    "parent_span_id",
    "name",
    "kind",
    "status",
    "started_at",
    "duration_ns",
    "attributes",
    "fingerprint",
)
_INSERT_SPANS = """
INSERT INTO spans (project_id, span_id, trace_id, parent_span_id, name, kind,
  status, started_at, duration_ns, attributes, ingest_fingerprint)
SELECT $1::uuid, s.* FROM unnest($2::uuid[], $3::uuid[], $4::uuid[], $5::text[],
  $6::text[], $7::text[], $8::timestamptz[], $9::bigint[], $10::jsonb[],
  $11::bytea[]) AS s
"""
_INSERT_KEYS = """
INSERT INTO span_keys (project_id, span_id, fingerprint, started_at)
SELECT $1::uuid, k.* FROM unnest($2::uuid[], $3::bytea[], $4::timestamptz[]) AS k
ON CONFLICT (project_id, span_id) DO NOTHING RETURNING span_id
"""


class Conflict(Exception):
    """Same project and span ID with other content; the batch is rolled back."""


async def lock(conn, project_id: UUID, *, shared: bool) -> None:
    suffix = "_shared" if shared else ""
    await conn.execute(
        f"SELECT pg_advisory_xact_lock{suffix}(hashtextextended($1::text, 0))",
        str(project_id),
    )


def _columns(rows) -> list[list]:
    return [[getattr(row, name) for row in rows] for name in _FIELDS]


async def ingest(conn, variant: str, spans: list) -> dict:
    """Commit one single-project batch and count what happened to it."""
    project = spans[0].project_id
    rows = {span.span_id: span for span in spans}
    async with conn.transaction():
        await lock(conn, project, shared=True)
        before, deleted = await conn.fetchrow(
            "SELECT (SELECT ingest_before FROM projects WHERE id = $1), "
            "ARRAY(SELECT span_id FROM deleted_spans "
            "WHERE project_id = $1 AND span_id = ANY($2::uuid[]))",
            project,
            list(rows),
        )
        dropped = set(deleted) | {
            key
            for key, row in rows.items()
            if before is not None and row.started_at < before
        }
        live = [rows[key] for key in sorted(rows) if key not in dropped]
        accepted: set = set()
        if live and variant == "range":
            returned = await conn.fetch(
                _INSERT_KEYS,
                project,
                [row.span_id for row in live],
                [row.fingerprint for row in live],
                [row.started_at for row in live],
            )
            accepted = {record[0] for record in returned}
            if accepted:
                new = [row for row in live if row.span_id in accepted]
                await conn.execute(_INSERT_SPANS, project, *_columns(new))
        elif live:
            returned = await conn.fetch(
                _INSERT_SPANS
                + " ON CONFLICT (project_id, span_id) DO NOTHING RETURNING span_id",
                project,
                *_columns(live),
            )
            accepted = {record[0] for record in returned}
        existing = [row.span_id for row in live if row.span_id not in accepted]
        if existing:
            # A new statement sees rows committed while the insert waited.
            table, column = (
                ("span_keys", "fingerprint")
                if variant == "range"
                else ("spans", "ingest_fingerprint")
            )
            stored = await conn.fetch(
                f"SELECT span_id, {column} FROM {table} "
                "WHERE project_id = $1 AND span_id = ANY($2::uuid[])",
                project,
                existing,
            )
            if len(stored) != len(existing) or any(
                rows[key].fingerprint != value for key, value in stored
            ):
                raise Conflict
        derived = [rows[key] for key in accepted if rows[key].body is not None]
        if derived:
            await conn.execute(
                "INSERT INTO derived SELECT $1::uuid, d.* "
                "FROM unnest($2::uuid[], $3::text[]) AS d",
                project,
                [row.span_id for row in derived],
                [row.body for row in derived],
            )
    return {
        "accepted": len(accepted),
        "duplicates": len(spans) - len(accepted),
        "discarded": len(dropped),
    }


async def move_boundary(conn, before) -> None:
    await conn.execute(
        "UPDATE projects SET ingest_before = greatest(ingest_before, $1)", before
    )


async def _timed(durations: list, operation) -> int:
    begin = time.perf_counter()
    result = await operation
    durations.append(time.perf_counter() - begin)
    return result


async def _delete_batch(conn, variant, project, day, days, after):
    """One transaction: select, mark, delete. Returns the IDs removed."""
    async with conn.transaction():
        await lock(conn, project, shared=False)
        if variant == "range":
            # The partition keeps its rows until it goes, so walk it by key.
            records = await conn.fetch(
                f"SELECT span_id FROM {schema.partition(day)} "
                "WHERE project_id = $1 AND span_id > $2 ORDER BY span_id LIMIT $3",
                project,
                after,
                BATCH,
            )
        else:
            start = generator.day_start(day, days)
            records = await conn.fetch(
                "SELECT span_id FROM spans WHERE project_id = $1 "
                "AND started_at >= $2 AND started_at < $3 LIMIT $4",
                project,
                start,
                start + timedelta(days=1),
                BATCH,
            )
        ids = [record[0] for record in records]
        if ids:
            await conn.execute(
                "INSERT INTO deleted_spans (project_id, span_id) "
                "SELECT $1, unnest($2::uuid[]) ON CONFLICT DO NOTHING",
                project,
                ids,
            )
            table = "span_keys" if variant == "range" else "spans"
            await conn.execute(
                f"DELETE FROM {table} WHERE project_id = $1 "
                "AND span_id = ANY($2::uuid[])",
                project,
                ids,
            )
    return ids


async def lsn(conn):
    return await conn.fetchval("SELECT pg_current_wal_lsn()")


async def wal_since(conn, start) -> int:
    return int(
        await conn.fetchval("SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), $1)", start)
    )


async def expire_day(conn, variant, projects, day, days, method) -> dict:
    """Remove one day for every project.

    ``method`` is ``delete`` for the unpartitioned layouts, and ``drop`` or
    ``detach`` for partitions, which still need markers, keys and derived rows
    removed in batches first.
    """
    batches: list[float] = []
    removed = 0
    wal = await lsn(conn)
    begin = time.perf_counter()
    await move_boundary(conn, generator.day_start(day, days) + timedelta(days=1))
    for project in projects:
        after = UUID(int=0)
        while True:
            ids = await _timed(
                batches, _delete_batch(conn, variant, project, day, days, after)
            )
            removed += len(ids)
            if len(ids) < BATCH:
                break
            after = ids[-1]
    wal_rows = await wal_since(conn, wal)
    ddl: dict = {}
    if method != "delete":
        name = schema.partition(day)
        await conn.execute("SET lock_timeout = '10s'")
        statements = {"drop": f"DROP TABLE {name}"}
        if method == "detach":
            detach = f"ALTER TABLE spans DETACH PARTITION {name} CONCURRENTLY"
            statements = {"detach": detach, "drop_detached": statements["drop"]}
        for label, statement in statements.items():
            start = time.perf_counter()
            await conn.execute(statement)
            ddl[label] = time.perf_counter() - start
        await conn.execute("RESET lock_timeout")
    return {
        "method": method,
        "removed": removed,
        "batches": batches,
        "ddl": ddl,
        "seconds": time.perf_counter() - begin,
        # Only meaningful when nothing else is writing.
        "wal_rows_bytes": wal_rows,
        "wal_bytes": await wal_since(conn, wal),
    }
