"""Index entries read per ingested span: ``python -m benchmarks.fk_plan``.

Checks whether the server keeps a foreign key plan made while ``spans`` was
empty (NT-51). Batches go through the in-process ASGI application, its own
connection pools and the merged migrations, against a throwaway PostgreSQL 16
cluster on loopback. Every span is a model span of a project with text search,
so each one is checked by both foreign keys that reference ``spans``. Figures are the
``pg_stat_user_indexes`` and ``pg_stat_user_tables`` counters, never times. A
sequential scan reads no index entry, so it is reported too.
"""

import argparse
import asyncio
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

from benchmarks import environment
from benchmarks.cluster import Cluster
from benchmarks.loopback import require_loopback
from benchmarks.server import (
    LIMITS,
    ORIGIN,
    SERVER,
    SPANS_PER_BATCH,
    make_batch,
    prepare_database,
    seed,
    stored_payloads,
)

DATABASE = "noinxtrace_fk_plan"
RUNTIME = "noinxtrace_runtime"
SIZES = (1000, 5000, 20000)
_TABLES = "('spans', 'traces', 'usage_estimates', 'span_search_text')"
# Entries read per index, and rows read by sequential scans per table.
READ_STATS = (
    "SELECT indexrelname, idx_tup_read FROM pg_stat_user_indexes "
    f"WHERE relname IN {_TABLES} UNION ALL "
    "SELECT 'seq_scan:' || relname, seq_tup_read FROM pg_stat_user_tables "
    f"WHERE relname IN {_TABLES}"
)
# The state NT-50 leaves: the duplicate unique constraint is gone and the foreign
# keys rest on the primary key. Applied to the disposable database only.
DROP_DUPLICATE = """
DO $drop_duplicate$
DECLARE fk record;
BEGIN
    FOR fk IN SELECT conname, conrelid::regclass AS source,
            pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE contype = 'f' AND confrelid = 'public.spans'::regclass
    LOOP
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', fk.source, fk.conname);
        PERFORM set_config('nt51.' || fk.conname,
            format('ALTER TABLE %s ADD CONSTRAINT %I %s',
                fk.source, fk.conname, fk.definition), true);
    END LOOP;
    ALTER TABLE public.spans DROP CONSTRAINT uq_spans_project_id_span_id;
    FOR fk IN SELECT name FROM (VALUES
        ('fk_usage_estimates_project_id_span_id_spans'),
        ('fk_span_search_text_project_id_span_id_spans')) AS names(name)
    LOOP
        EXECUTE current_setting('nt51.' || fk.name);
    END LOOP;
END;
$drop_duplicate$
"""
# A candidate index that offers both columns of the foreign key check first.
SPAN_FIRST = "CREATE UNIQUE INDEX ux_bench_span_project ON spans (span_id, project_id)"
LATER_ANALYZE = (
    "ALTER TABLE spans SET (autovacuum_analyze_threshold = 1000,"
    " autovacuum_analyze_scale_factor = 0)"
)
# name: (statements run as owner before the first request, ingest options)
NEW_INSTALL = {
    "new": ((), {}),
    "new_concurrent": ((), {"concurrency": 8}),
    "new_without_duplicate": ((DROP_DUPLICATE,), {}),
    "analyze_empty": (("ANALYZE",), {}),
    "vacuum_analyze_empty": (("VACUUM (ANALYZE)",), {}),
    "custom_plan": (
        (f"ALTER ROLE {RUNTIME} SET plan_cache_mode = 'force_custom_plan'",),
        {},
    ),
    "custom_plan_without_duplicate": (
        (
            DROP_DUPLICATE,
            f"ALTER ROLE {RUNTIME} SET plan_cache_mode = 'force_custom_plan'",
        ),
        {},
    ),
    "recycle": ((), {"recycle": True}),
    "span_first_index": ((SPAN_FIRST,), {}),
    "span_first_without_duplicate": ((DROP_DUPLICATE, SPAN_FIRST), {}),
}
# name: what happens to the restored copy before the application starts
RESTORED = {
    "restored": None,
    "restored_analyzed": "analyze",
    "restored_autovacuum": "autovacuum",
}
AUTOVACUUM = {
    "autovacuum": (),
    "autovacuum_threshold_1000": (LATER_ANALYZE,),
    "autovacuum_without_duplicate": (DROP_DUPLICATE,),
}
SCENARIOS = (*NEW_INSTALL, *RESTORED, *AUTOVACUUM)


def per_span(before: dict, after: dict, spans: int) -> dict:
    """Reads per inserted span of every index or sequential scan that read any."""
    if spans <= 0:
        raise ValueError("an interval needs inserted spans")
    return {
        name: round((reads - before.get(name, 0)) / spans, 2)
        for name, reads in sorted(after.items())
        if reads - before.get(name, 0) > 0
    }


@asynccontextmanager
async def owner_connection(url: str):
    from sqlalchemy import pool
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        url, poolclass=pool.NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


async def execute(url: str, *statements: str) -> list:
    async with owner_connection(url) as connection:
        rows = []
        for statement in statements:
            result = await connection.exec_driver_sql(statement)
            rows = result.all() if result.returns_rows else []
        return rows


class Server:
    """The application with its production pools, and the counters it causes."""

    def __init__(self, owner: str, project: dict, app, client) -> None:
        self.owner, self.project, self.app, self.client = owner, project, app, client
        self.payloads = stored_payloads()
        self.sent = 0
        self.retried = 0

    @property
    def engines(self) -> list:
        return [
            self.app.state.context.session_factory.kw["bind"],
            self.app.state.admission_sessions.kw["bind"],
        ]

    async def ingest(self, spans: int, concurrency: int = 1) -> None:
        async def post() -> None:
            batch = make_batch(self.payloads, self.sent)
            self.sent += SPANS_PER_BATCH
            # A batch refused with 503 is sent again, as a client would. The
            # counters then include what the refused attempt read.
            for _ in range(20):
                response = await self.client.post(
                    "/v1/ingest",
                    headers={"Authorization": f"Bearer {self.project['key']}"},
                    json=batch,
                )
                if response.status_code != 503:
                    break
                self.retried += 1
                await asyncio.sleep(1)
            response.raise_for_status()

        target = self.sent + spans
        while self.sent < target:
            waves = min(concurrency, (target - self.sent) // SPANS_PER_BATCH or 1)
            await asyncio.gather(*(post() for _ in range(waves)))

    async def reads(self) -> dict:
        """Publish the statistics of every open backend, then read them."""
        for engine in self.engines:
            connections = [
                await engine.connect() for _ in range(engine.pool.checkedin())
            ]
            for connection in connections:
                await connection.exec_driver_sql("SELECT pg_stat_force_next_flush()")
                await connection.commit()
                await connection.close()
        return dict(tuple(row) for row in await execute(self.owner, READ_STATS))

    async def backends(self) -> dict:
        rows = await execute(
            self.owner,
            "SELECT application_name, count(*) FROM pg_stat_activity "
            f"WHERE usename = '{RUNTIME}' GROUP BY 1",
        )
        return dict(tuple(row) for row in rows)

    async def recycle(self) -> None:
        for engine in self.engines:
            await engine.dispose()

    async def grow(self, sizes, concurrency: int = 1, recycle: bool = False) -> list:
        """Ingest up to each size and report the interval that ends there."""
        intervals = []
        start = self.sent
        for index, size in enumerate(sizes):
            before, first = await self.reads(), self.sent
            retried = self.retried
            await self.ingest(start + size - self.sent, concurrency)
            intervals.append(
                {
                    "spans_before": first - start,
                    "spans": self.sent - start,
                    "read_per_span": per_span(
                        before, await self.reads(), self.sent - first
                    ),
                    "backends": await self.backends(),
                    "retried_503": self.retried - retried,
                }
            )
            if recycle and index == 0:
                await self.recycle()
        return intervals


@asynccontextmanager
async def serving(owner: str, project: dict):
    from app.main import create_app
    from httpx2 import ASGITransport, AsyncClient

    app = create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
    ):
        yield Server(owner, project, app, client)


async def install(cluster: Cluster, autovacuum: bool) -> tuple[str, dict]:
    """A migrated, seeded database, as the Compose stack leaves it."""
    from app.core.ingest_keys import load_peppers

    owner = await prepare_database(cluster, DATABASE)
    await execute(
        owner,
        f"ALTER SYSTEM SET autovacuum = {'on' if autovacuum else 'off'}",
        "SELECT pg_reload_conf()",
    )
    return owner, (await seed(owner, load_peppers()))[0]


async def autoanalyzed_after(url: str, limit: int = 180) -> int | None:
    """Turn autovacuum on and return the seconds until it analyzes ``spans``."""
    await execute(url, "ALTER SYSTEM SET autovacuum = on", "SELECT pg_reload_conf()")
    for waited in range(0, limit, 5):
        rows = await execute(
            url,
            "SELECT autoanalyze_count FROM pg_stat_user_tables "
            "WHERE relid = 'spans'::regclass",
        )
        if rows[0][0]:
            return waited
        await asyncio.sleep(5)
    return None


async def restore(cluster: Cluster, args, before_start: str | None) -> list | dict:
    """Back up a loaded database, restore it elsewhere and serve the copy."""
    owner, project = await install(cluster, autovacuum=False)
    async with serving(owner, project) as server:
        await server.ingest(args.sizes[-1], concurrency=8)
    dump = cluster.directory / "backup.dump"
    env = os.environ | {"PGPASSWORD": cluster.password}
    connect = ["-h", "127.0.0.1", "-p", str(cluster.port), "-U", "postgres"]
    await execute(owner, "CREATE DATABASE restored TEMPLATE template0")
    for command in (
        [cluster._tool("pg_dump"), *connect, "-Fc", "-f", str(dump), DATABASE],
        [cluster._tool("pg_restore"), *connect, "-d", "restored", str(dump)],
    ):
        subprocess.run(command, env=env, check=True, timeout=300)  # noqa: ASYNC221
    copy = require_loopback(cluster.url("postgres", cluster.password, "restored"))
    runtime = os.environ["NOINXTRACE_DATABASE_URL"]
    os.environ["NOINXTRACE_DATABASE_URL"] = runtime.rsplit("/", 1)[0] + "/restored"
    waited = None
    if before_start == "analyze":
        await execute(copy, "ANALYZE")
    elif before_start == "autovacuum":
        waited = await autoanalyzed_after(copy)
    async with serving(copy, project) as server:
        intervals = await server.grow(args.restored_sizes)
    if before_start != "autovacuum":
        return intervals
    return {"autoanalyzed_after_seconds": waited, "intervals": intervals}


async def watch_autovacuum(cluster: Cluster, statements, args) -> list:
    """Ingest at a fixed rate with default autovacuum and sample the counters."""
    owner, project = await install(cluster, autovacuum=True)
    if statements:
        await execute(owner, *statements)
    samples = []
    async with serving(owner, project) as server:
        start = time.monotonic()
        previous, first = await server.reads(), 0
        for number in range(1, args.seconds // args.sample + 1):
            due = start + number * args.sample
            while time.monotonic() < due:
                if server.sent < args.rate * (time.monotonic() - start):
                    await server.ingest(SPANS_PER_BATCH)
                else:
                    await asyncio.sleep(0.05)
            reads = await server.reads()
            table = await execute(
                owner,
                "SELECT autoanalyze_count, reltuples FROM pg_stat_user_tables "
                "JOIN pg_class ON pg_class.oid = relid WHERE relid = 'spans'::regclass",
            )
            samples.append(
                {
                    "seconds": number * args.sample,
                    "spans": server.sent,
                    "autoanalyzes": table[0][0],
                    "planner_rows": table[0][1],
                    "read_per_span": per_span(previous, reads, server.sent - first),
                }
            )
            previous, first = reads, server.sent
    return samples


async def measure(cluster: Cluster, name: str, args) -> list:
    if name in RESTORED:
        return await restore(cluster, args, RESTORED[name])
    if name in AUTOVACUUM:
        return await watch_autovacuum(cluster, AUTOVACUUM[name], args)
    statements, options = NEW_INSTALL[name]
    owner, project = await install(cluster, autovacuum=False)
    if statements:
        await execute(owner, *statements)
    async with serving(owner, project) as server:
        return await server.grow(args.sizes, **options)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", help="directory of PostgreSQL 16 binaries")
    parser.add_argument(
        "--scenarios", nargs="+", choices=SCENARIOS, default=list(SCENARIOS)
    )
    parser.add_argument(
        "--sizes",
        type=int,
        nargs="+",
        default=list(SIZES),
        help="cumulative spans at which to report",
    )
    parser.add_argument(
        "--restored-sizes",
        type=int,
        nargs="+",
        default=[1000],
        help="cumulative spans ingested into the restored copy",
    )
    parser.add_argument("--seconds", type=int, default=180, help="autovacuum watch")
    parser.add_argument("--sample", type=int, default=15, help="seconds per sample")
    parser.add_argument("--rate", type=int, default=100, help="spans/s offered")
    parser.add_argument("--out", type=Path, help="JSON file outside the repository")
    args = parser.parse_args()
    sys.path.insert(0, str(SERVER))
    logging.disable(logging.CRITICAL)
    os.environ.update(LIMITS)
    os.environ["NOINXTRACE_ALLOWED_ORIGINS"] = ORIGIN
    os.environ["NOINXTRACE_INGEST_KEY_PEPPER"] = secrets.token_urlsafe(32)

    import app as server_package

    if not Path(server_package.__file__).resolve().is_relative_to(SERVER):
        raise SystemExit("the imported server is not the one in this checkout")

    results = {}
    for name in args.scenarios:
        # A cluster each: roles, settings and statistics are cluster-wide.
        with Cluster(args.pg_bin) as cluster:
            results[name] = asyncio.run(measure(cluster, name, args))
        print(json.dumps({name: results[name]}), file=sys.stderr, flush=True)
    out = args.out or Path(tempfile.gettempdir()) / "noinxtrace-fk-plan.json"
    out.write_text(
        json.dumps(
            {"environment": environment.capture(), "scenarios": results}, indent=2
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
