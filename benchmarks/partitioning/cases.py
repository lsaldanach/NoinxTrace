"""Deduplication and retention correctness, asserted on each layout."""

import asyncio
import random
from datetime import timedelta

from benchmarks.partitioning import generator, ops


def check(condition: bool, case: str) -> None:
    if not condition:
        raise AssertionError(case)


async def _count(conn, span) -> int:
    return await conn.fetchval(
        "SELECT count(*) FROM spans WHERE project_id = $1 AND span_id = $2",
        span.project_id,
        span.span_id,
    )


async def _conflicts(conn, variant, spans) -> bool:
    try:
        await ops.ingest(conn, variant, spans)
    except ops.Conflict:
        return True
    return False


def moved(span, delta: timedelta):
    """A retry that claims another start time, so its fingerprint differs."""
    started = span.started_at + delta
    return span._replace(
        started_at=started,
        fingerprint=generator.fingerprint(span.span_id, started, span.attributes),
    )


async def deduplication(conn, other, variant: str, days: int) -> list[str]:
    """Run every case on fresh IDs; ``other`` is a second connection."""
    rng = random.Random(f"{generator.SEED}:cases")
    project = generator.project_ids()[0]
    boundary = generator.day_start(days - 2, days)

    def new(at):
        return generator.make_span(rng, project, generator.uuid(rng), None, at)

    span = new(boundary - timedelta(milliseconds=100))
    first = await ops.ingest(conn, variant, [span])
    check(first["accepted"] == 1, "new span is accepted")
    again = await ops.ingest(conn, variant, [span])
    check(again["accepted"] == 0 and await _count(conn, span) == 1, "exact duplicate")

    changed = span._replace(fingerprint=generator.fingerprint("changed"))
    companion = new(boundary)
    check(await _conflicts(conn, variant, [companion, changed]), "conflict")
    check(await _count(conn, companion) == 0, "conflict rolls back the whole batch")

    late = new(generator.day_start(days - 8, days) + timedelta(hours=3))
    result = await ops.ingest(conn, variant, [late])
    check(result["accepted"] == 1, "late span lands in its old range")

    child = new(boundary + timedelta(seconds=2))
    parent = new(boundary - timedelta(seconds=2))
    await ops.ingest(conn, variant, [child])
    result = await ops.ingest(conn, variant, [parent])
    check(result["accepted"] == 1, "out-of-order parent is accepted")

    check(
        (await ops.ingest(conn, variant, [span]))["accepted"] == 0,
        "retry after newer ranges have data is a duplicate",
    )
    across = moved(span, timedelta(milliseconds=200))
    check(across.started_at >= boundary, "retry crosses the boundary")
    check(await _conflicts(conn, variant, [across]), "conflicting retry, changed start")
    check(await _count(conn, span) == 1, "one row per project and span ID")

    racing = new(boundary)
    results = await asyncio.gather(
        ops.ingest(conn, variant, [racing]), ops.ingest(other, variant, [racing])
    )
    check(sorted(r["accepted"] for r in results) == [0, 1], "concurrent duplicate")

    passed = [
        "new",
        "exact duplicate",
        "conflict is atomic",
        "late",
        "out of order",
        "retry after boundary",
        "conflicting retry with changed start",
        "concurrent duplicate",
    ]
    if variant == "range":
        passed += await _partition_limits(conn, new(boundary), days)
    return passed


async def _partition_limits(conn, span, days) -> list[str]:
    import asyncpg

    try:
        await conn.execute("ALTER TABLE spans ADD UNIQUE (project_id, span_id)")
    except asyncpg.FeatureNotSupportedError:
        pass
    else:
        raise AssertionError("PostgreSQL accepted a unique key without started_at")

    transaction = conn.transaction()
    await transaction.start()
    for row in (span, moved(span, timedelta(days=-1))):
        await conn.execute(
            "INSERT INTO spans (project_id, span_id, trace_id, name, kind, status, "
            "started_at, duration_ns) VALUES ($1, $2, $3, 'x', 'tool', 'success', "
            "$4, 1)",
            row.project_id,
            row.span_id,
            row.trace_id,
            row.started_at,
        )
    copies = await _count(conn, span)
    await transaction.rollback()
    check(copies == 2, "without the key table the changed start is stored twice")

    future = span._replace(
        span_id=generator.uuid(random.Random(1)),
        started_at=generator.END + timedelta(days=30),
    )
    try:
        await ops.ingest(conn, "range", [future])
    except asyncpg.CheckViolationError:
        pass
    else:
        raise AssertionError("a span without a partition was stored")
    return [
        "unique key without partition column refused",
        "composite key alone allows a second copy",
        "span without a partition is refused",
    ]


async def expiry(conn, variant: str, expired: list, days: int) -> list[str]:
    """``expired`` holds spans removed by retention, oldest day."""
    span = expired[0]
    later = moved(span, generator.day_start(days - 1, days) - span.started_at)
    for retry in (span, later):
        result = await ops.ingest(conn, variant, [retry])
        check(result["discarded"] == 1, "marker discards a retry of an expired span")
    check(await _count(conn, span) == 0, "expired span stays gone")

    await conn.execute(
        "DELETE FROM deleted_spans WHERE project_id = $1 AND span_id = $2",
        span.project_id,
        span.span_id,
    )
    result = await ops.ingest(conn, variant, [span])
    check(result["discarded"] == 1, "the boundary still discards the old start")
    result = await ops.ingest(conn, variant, [later])
    check(result["accepted"] == 1, "after the marker is purged a new start is accepted")
    return [
        "retry after expiry is discarded",
        "boundary covers a purged marker",
        "purged marker accepts a newer start",
    ]
