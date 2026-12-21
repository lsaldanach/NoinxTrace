"""Compare JSONB containment with full-text search on synthetic fixtures.

Both variants index the same generated text in scratch tables (nothing here
touches the application schema). The report records plans, index bytes and the
cost of writing rows with each index in place.

Run it against a disposable PostgreSQL 16 server on loopback:

    NOINXTRACE_TEST_DATABASE_URL=postgresql+asyncpg://user:pass@127.0.0.1/postgres \
        py -m uv run python tests/db/search_bench.py --rows 100000

The URL must be a loopback ``postgresql+asyncpg`` URL. The script creates and
drops its own database. It is also exercised, at small size, by
``test_search_plans.py``.
"""

import argparse
import asyncio
import json
import os
import random
import re
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

PROJECTS = 4
WORDS_PER_ROW = 40
VOCABULARY = 5000
BATCH = 1000
_EXECUTION = re.compile(r"Execution Time: ([0-9.]+) ms")

# Text columns share one shape. Only the searchable representation differs.
_TABLES = {
    "bench_none": ("body text NOT NULL", []),
    "bench_fts": (
        (
            "body text NOT NULL, "
            "document tsvector GENERATED ALWAYS AS "
            "(to_tsvector('simple'::regconfig, body)) STORED"
        ),
        ["CREATE INDEX ix_bench_fts_document ON bench_fts USING gin (document)"],
    ),
    "bench_jsonb": (
        "body text NOT NULL, tokens jsonb NOT NULL",
        [
            (
                "CREATE INDEX ix_bench_jsonb_tokens ON bench_jsonb "
                "USING gin (tokens jsonb_path_ops)"
            )
        ],
    ),
}
_COMMON = (
    "project_id uuid NOT NULL, span_id uuid NOT NULL, field text NOT NULL, "
    "started_at timestamptz NOT NULL"
)
_TIME_INDEX = (
    "CREATE INDEX ix_{table}_project_time ON {table} (project_id, started_at DESC)"
)


def synthetic_rows(count: int, seed: int = 20):
    """Yield deterministic rows. Word frequency follows a Zipf-like curve."""
    rng = random.Random(seed)
    words = [f"w{n:04d}" for n in range(VOCABULARY)]
    weights = [1 / (rank + 1) for rank in range(VOCABULARY)]
    projects = [UUID(int=n + 1) for n in range(PROJECTS)]
    for number in range(count):
        chosen = rng.choices(words, weights, k=WORDS_PER_ROW)
        yield {
            "project_id": projects[number % PROJECTS],
            "span_id": uuid4(),
            "field": "input" if number % 2 else "output",
            # Spread over 30 days: the 15-day window used below keeps about half.
            "started_at": datetime(2026, 1, 1 + number % 30, number % 24, tzinfo=UTC),
            "body": " ".join(chosen),
            "tokens": json.dumps(sorted(set(chosen))),
        }


async def _create(connection: AsyncConnection) -> None:
    for table, (columns, indexes) in _TABLES.items():
        await connection.exec_driver_sql(f"CREATE TABLE {table} ({_COMMON}, {columns})")
        await connection.exec_driver_sql(_TIME_INDEX.format(table=table))
        for statement in indexes:
            await connection.exec_driver_sql(statement)


async def _load(connection: AsyncConnection, table: str, rows: list[dict]) -> float:
    names = ["project_id", "span_id", "field", "started_at", "body"]
    values = ["CAST(:project_id AS uuid)", "CAST(:span_id AS uuid)", ":field"]
    values += ["CAST(:started_at AS timestamptz)", ":body"]
    if table == "bench_jsonb":
        names.append("tokens")
        values.append("CAST(:tokens AS jsonb)")
    statement = sa.text(
        f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join(values)})"
    )
    started = time.perf_counter()
    for first in range(0, len(rows), BATCH):
        batch = [
            {
                **row,
                "project_id": str(row["project_id"]),
                "span_id": str(row["span_id"]),
            }
            for row in rows[first : first + BATCH]
        ]
        await connection.execute(statement, batch)
    return time.perf_counter() - started


def _explain(rows) -> tuple[str, float | None]:
    text = "\n".join(rows)
    found = _EXECUTION.search(text)
    return text, float(found.group(1)) if found else None


async def _plan(connection: AsyncConnection, sql: str, params: dict):
    result = await connection.execute(
        sa.text(f"EXPLAIN (ANALYZE, BUFFERS) {sql}"), params
    )
    return _explain(list(result.scalars()))


async def run(
    connection: AsyncConnection, rows: int, *, force_index: bool = False
) -> dict:
    """Load fixtures, measure and return plans, sizes and timings.

    ``force_index`` disables sequential scans so a small fixture still shows the
    plan each index supports. Leave it off to see what the planner prefers.
    """
    data = list(synthetic_rows(rows))
    await _create(connection)
    load_seconds = {}
    for table in _TABLES:
        load_seconds[table] = await _load(connection, table, data)
    for table in _TABLES:
        await connection.exec_driver_sql(f"ANALYZE {table}")
    # Fold the GIN pending lists in so index bytes compare settled structures.
    for index in ("ix_bench_fts_document", "ix_bench_jsonb_tokens"):
        await connection.exec_driver_sql(f"SELECT gin_clean_pending_list('{index}')")
    if force_index:
        await connection.exec_driver_sql("SET LOCAL enable_seqscan = off")

    sizes = {}
    for table in _TABLES:
        found = await connection.execute(
            sa.text(
                "SELECT c.relname, pg_relation_size(c.oid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = CAST(:table AS regclass) ORDER BY c.relname"
            ),
            {"table": table},
        )
        heap = await connection.scalar(
            sa.text("SELECT pg_relation_size(CAST(:table AS regclass))"),
            {"table": table},
        )
        sizes[table] = {"heap": heap, **dict(found.tuples().all())}

    project = str(UUID(int=1))
    window = {
        "start": datetime(2026, 1, 1, tzinfo=UTC),
        "end": datetime(2026, 1, 16, tzinfo=UTC),
    }
    # Rare, common and two-term lookups, from the fixture's frequency curve. The
    # unscoped case drops the project and window so only the text index applies.
    cases = {
        "rare term": (["w4000"], True),
        "common term": (["w0003"], True),
        "two terms": (["w0010", "w0200"], True),
        "rare term, no scope": (["w4000"], False),
        "two terms, no scope": (["w0010", "w0200"], False),
    }
    plans = {}
    for label, (terms, scoped) in cases.items():
        fts_query = " && ".join(
            f"phraseto_tsquery('simple'::regconfig, :t{n})" for n in range(len(terms))
        )
        scope = (
            (
                "project_id = CAST(:project AS uuid) AND "
                "started_at >= CAST(:start AS timestamptz) AND "
                "started_at < CAST(:end AS timestamptz) AND "
            )
            if scoped
            else ""
        )
        base = {"project": project, **window} if scoped else {}
        statements = {
            "fts": (
                (
                    f"SELECT span_id FROM bench_fts WHERE {scope}"
                    f"document @@ ({fts_query})"
                ),
                base | {f"t{n}": term for n, term in enumerate(terms)},
            ),
            "jsonb": (
                (
                    f"SELECT span_id FROM bench_jsonb WHERE {scope}"
                    "tokens @> CAST(:contains AS jsonb)"
                ),
                base | {"contains": json.dumps(terms)},
            ),
        }
        plans[label] = {}
        for variant, (sql, bound) in statements.items():
            text, millis = await _plan(connection, sql, bound)
            count = len((await connection.execute(sa.text(sql), bound)).all())
            plans[label][variant] = {"plan": text, "ms": millis, "rows": count}
    return {
        "rows": rows,
        "load_seconds": load_seconds,
        "sizes": sizes,
        "plans": plans,
    }


def report(result: dict) -> str:
    """Render the measurements as Markdown for the read README or a pull request."""
    rows = result["rows"]
    lines = [
        (
            f"Synthetic fixture: {rows} projection rows, {WORDS_PER_ROW} words "
            f"each, {PROJECTS} projects, vocabulary {VOCABULARY}."
        ),
        "",
        "| Variant | Load seconds | Rows per second | Heap bytes | Text index bytes |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for table, seconds in result["load_seconds"].items():
        sizes = result["sizes"][table]
        text_index = sum(
            size
            for name, size in sizes.items()
            if name in ("ix_bench_fts_document", "ix_bench_jsonb_tokens")
        )
        lines.append(
            f"| {table} | {seconds:.2f} | {rows / seconds:,.0f} | "
            f"{sizes['heap']:,} | {text_index:,} |"
        )
    lines += [
        "",
        "| Query | Variant | Execution ms | Rows |",
        "| --- | --- | ---: | ---: |",
    ]
    for label, variants in result["plans"].items():
        for variant, data in variants.items():
            lines.append(f"| {label} | {variant} | {data['ms']} | {data['rows']} |")
    lines += ["", "Plans:"]
    for label, variants in result["plans"].items():
        for variant, data in variants.items():
            lines += ["", f"{label} / {variant}", "", "```text", data["plan"], "```"]
    return "\n".join(lines)


async def main(rows: int) -> None:
    value = os.environ.get("NOINXTRACE_TEST_DATABASE_URL")
    if not value:
        raise SystemExit("Set NOINXTRACE_TEST_DATABASE_URL to a loopback server")
    url = make_url(value)
    if url.drivername != "postgresql+asyncpg" or url.host not in {"127.0.0.1", "::1"}:
        raise SystemExit("Use a postgresql+asyncpg loopback URL")
    name = f"noinxtrace_bench_{uuid4().hex}"
    admin = create_async_engine(
        url, isolation_level="AUTOCOMMIT", poolclass=pool.NullPool
    )
    async with admin.connect() as connection:
        await connection.exec_driver_sql(f"CREATE DATABASE {name} TEMPLATE template0")
    try:
        engine = create_async_engine(
            url.set(database=name), poolclass=pool.NullPool, hide_parameters=True
        )
        async with engine.begin() as connection:
            print(report(await run(connection, rows)))
        await engine.dispose()
    finally:
        async with admin.connect() as connection:
            await connection.exec_driver_sql(f"DROP DATABASE {name}")
        await admin.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=100_000)
    asyncio.run(main(parser.parse_args().rows))
