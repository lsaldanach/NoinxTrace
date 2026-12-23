"""``python -m benchmarks.partitioning.runner --out <file outside the repo>``.

Each repetition builds every layout in a fresh database with the same seeded
spans, in a balanced order, and drops it afterwards. A small first pass is
discarded. ``--url`` uses an existing loopback server instead of a throwaway one.
"""

import argparse
import asyncio
import json
import random
import shutil
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from benchmarks import environment, stats, stops
from benchmarks.cluster import Cluster
from benchmarks.loopback import require_loopback
from benchmarks.partitioning import cases, generator, ops, schema

FULL = {
    "spans": 100_000,
    "cold_spans": 20_000,
    "days": 16,
    "expired_days": 4,
    "repetitions": 4,
    "read_warmup": 50,
    "read_samples": 300,
    "dedup_batches": 100,
    "baseline_seconds": 3.0,
    "max_seconds": 1500,
    "warmup_pass": True,
}
QUICK = FULL | {
    "spans": 3000,
    "cold_spans": 1000,
    "days": 10,
    "repetitions": 1,
    "read_warmup": 2,
    "read_samples": 20,
    "dedup_batches": 3,
    "baseline_seconds": 0.3,
    "max_seconds": 300,
    "warmup_pass": False,
}
WRITERS = 4
# A healthy load reads a few index entries per span. A plan that walks a whole
# project for every foreign key check reads hundreds.
MAX_READS_PER_SPAN = 10
# Williams square: each layout takes each position, and follows each other, once.
_ORDERS = ((0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1))
# Applied to a cluster the runner owns, and recorded either way.
SETTINGS = {
    "shared_buffers": "256MB",
    "work_mem": "8MB",
    "maintenance_work_mem": "64MB",
    "max_wal_size": "512MB",
    "checkpoint_timeout": "30min",
    "autovacuum": "off",
}
RECORDED = (
    *SETTINGS,
    "server_version",
    "fsync",
    "synchronous_commit",
    "full_page_writes",
    "wal_compression",
    "enable_partition_pruning",
    "plan_cache_mode",
    "jit",
)

_RECENT = (
    "SELECT span_id, trace_id, name, status, started_at FROM spans "
    "WHERE project_id = $1 AND started_at >= $2 AND started_at < $3 "
    "ORDER BY started_at DESC, span_id DESC LIMIT 100"
)
_TOTALS = (
    "SELECT count(*), sum(duration_ns) FROM spans "
    "WHERE project_id = $1 AND started_at >= $2 AND started_at < $3"
)
_TRACE = (
    "SELECT span_id, parent_span_id, name, status, started_at FROM spans "
    "WHERE project_id = $1 AND trace_id = $2{} ORDER BY started_at, span_id LIMIT 100"
)
READS = {
    "range_hour": _RECENT,
    "range_day_totals": _TOTALS,
    # As the application asks today, with no time bound.
    "trace": _TRACE.format(""),
    # Bounded by the trace's start, which only the application could add.
    "trace_bounded": _TRACE.format(" AND started_at >= $3 AND started_at < $4"),
}
_DATA_SIZE = (
    "SELECT sum(pg_total_relation_size(oid))::bigint FROM pg_class "
    "WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"
)


def database_url(url: str, database: str) -> str:
    """The loopback server URL pointed at ``database``, in asyncpg's form."""
    parts = urlsplit(require_loopback(url))
    if parts.scheme not in ("postgresql", "postgresql+asyncpg"):
        raise ValueError("expected a PostgreSQL URL")
    return urlunsplit(("postgresql", parts.netloc, f"/{database}", "", ""))


def order(repetition: int) -> list[str]:
    """Balanced over four repetitions."""
    return [schema.VARIANTS[index] for index in _ORDERS[repetition % len(_ORDERS)]]


class Statistics:
    """``ANALYZE`` when the default autoanalyze threshold is passed.

    A table is due once it gained more than 50 rows plus 10% of what it held.
    Like autovacuum, only partitions are analyzed, never the partitioned parent.
    """

    def __init__(self, variant: str, days: int) -> None:
        self.variant, self.first = variant, generator.day_start(0, days)
        self.pending: dict = {}
        self.analyzed: dict = {}
        self.seconds, self.runs = 0.0, 0

    def add(self, batch: list) -> None:
        tables = []
        for span in batch:
            if self.variant == "range":
                day = (span.started_at - self.first).days
                tables += [schema.partition(day), "span_keys"]
            else:
                tables.append("spans")
            if span.body is not None:
                tables.append("derived")
        for table in tables:
            self.pending[table] = self.pending.get(table, 0) + 1

    def due(self) -> list[str]:
        return sorted(
            table
            for table, rows in self.pending.items()
            if rows > 50 + self.analyzed.get(table, 0) // 10
        )

    async def run(self, conn) -> None:
        for table in self.due():
            begin = time.perf_counter()
            await conn.execute(f"ANALYZE {table}")
            self.seconds += time.perf_counter() - begin
            self.runs += 1
            self.analyzed[table] = self.analyzed.get(table, 0) + self.pending.pop(table)


async def index_reads(connections) -> dict:
    """Index scans and entries read since the database was created."""
    for conn in connections:
        await conn.execute("SELECT pg_stat_force_next_flush()")
    rows = await connections[0].fetch(
        "SELECT coalesce(pg_partition_root(indexrelid), indexrelid::regclass)::text, "
        "sum(idx_scan)::bigint, sum(idx_tup_read)::bigint "
        "FROM pg_stat_user_indexes GROUP BY 1 "
        "UNION ALL "
        "SELECT 'seq:' || coalesce(pg_partition_root(relid), relid::regclass)::text, "
        "sum(seq_scan)::bigint, coalesce(sum(seq_tup_read), 0)::bigint "
        "FROM pg_stat_user_tables GROUP BY 1"
    )
    return {name: {"scans": scans, "read": read} for name, scans, read in rows}


def excessive_reads(reads: dict, spans: int) -> dict:
    """Entries read per inserted span, for whatever passes the limit."""
    return {
        name: round(value["read"] / spans, 1)
        for name, value in reads.items()
        if value["read"] > MAX_READS_PER_SPAN * spans
    }


def literals(arguments) -> str:
    """The synthetic UUIDs and timestamps of a read, quoted for ``EXECUTE``."""
    return ", ".join(
        f"'{a.isoformat() if isinstance(a, datetime) else a}'" for a in arguments
    )


def read_plan(spans: list, days: int, expired: int, count: int) -> dict:
    """The same query arguments for every layout, drawn from retained days."""
    rng = random.Random(f"{generator.SEED}:reads")
    keep = generator.day_start(expired, days)
    traces: dict = {}
    for span in spans:
        start = traces.get(span.trace_id, (None, span.started_at))[1]
        traces[span.trace_id] = (span.project_id, min(start, span.started_at))
    live = [(key, *value) for key, value in traces.items() if value[1] >= keep]
    recent = [span for span in spans if span.started_at >= keep]
    plan: dict = {name: [] for name in READS}
    for _ in range(count):
        # Sampling a span weights projects and busy hours by their volume.
        span = rng.choice(recent)
        hour = span.started_at - timedelta(minutes=30)
        plan["range_hour"].append((span.project_id, hour, hour + timedelta(hours=1)))
        day = generator.day_start(rng.randrange(expired, days), days)
        plan["range_day_totals"].append(
            (rng.choice(recent).project_id, day, day + timedelta(days=1))
        )
        trace_id, project, start = rng.choice(live)
        plan["trace"].append((project, trace_id))
        plan["trace_bounded"].append(
            (project, trace_id, start, start + timedelta(days=1))
        )
    return plan


def plan_shape(explain: list, partitions: int) -> dict:
    """Node types, indexes and how many partitions were actually scanned."""
    nodes, indexes, scanned = [], set(), set()

    def walk(node):
        nodes.append(node["Node Type"])
        if "Index Name" in node:
            indexes.add(node["Index Name"])
        relation = node.get("Relation Name", "")
        if relation.startswith("spans_d") and node.get("Actual Loops", 0):
            scanned.add(relation)
        for child in node.get("Plans", ()):
            walk(child)

    walk(explain[0]["Plan"])
    result = {
        "nodes": sorted(set(nodes)),
        # Partition indexes are named per partition, so only count them.
        "indexes": sorted(i for i in indexes if not i.startswith("spans_d")),
        "partition_indexes": sum(i.startswith("spans_d") for i in indexes),
    }
    if partitions:
        result["partitions_scanned"] = len(scanned)
        result["partitions_pruned"] = partitions - len(scanned)
    return result


class Stop(Exception):
    pass


class Bench:
    def __init__(self, server_url: str, config: dict, directory: Path) -> None:
        self.server_url, self.config, self.directory = server_url, config, directory
        self.started = time.perf_counter()
        self.conditions = stops.StopConditions(
            max_seconds=config["max_seconds"], max_error_rate=None
        )

    async def connect(self, database: str = "postgres"):
        import asyncpg

        return await asyncpg.connect(database_url(self.server_url, database))

    async def guard(self, conn) -> None:
        reason = self.conditions.check(
            elapsed=time.perf_counter() - self.started,
            rss=environment.memory()[0],
            free_disk=shutil.disk_usage(self.directory).free,
            # pg_database_size takes most of a second on Windows.
            database=await conn.fetchval(_DATA_SIZE) or 0,
        )
        if reason:
            raise Stop(reason)

    async def settings(self) -> dict:
        conn = await self.connect()
        try:
            version = int(await conn.fetchval("SHOW server_version_num"))
            if not 160000 <= version < 170000:
                raise SystemExit("PostgreSQL 16 is required")
            return {name: await conn.fetchval(f"SHOW {name}") for name in RECORDED}
        finally:
            await conn.close()

    @asynccontextmanager
    async def database(self, variant: str, days: int):
        """A fresh database with the layout, as writer connections."""
        database = f"noinxtrace_partition_{uuid4().hex}"
        admin = await self.connect()
        await admin.execute(f"CREATE DATABASE {database} TEMPLATE template0")
        connections = []
        try:
            for _ in range(WRITERS):
                connections.append(await self.connect(database))
            await connections[0].execute(schema.ddl(variant, days))
            await connections[0].executemany(
                "INSERT INTO projects (id) VALUES ($1)",
                [(project,) for project in generator.project_ids()],
            )
            yield connections
        finally:
            for conn in connections:
                await conn.close()
            await admin.execute(f"DROP DATABASE {database} WITH (FORCE)")
            await admin.close()

    async def run(self, variant, spans, config, repetition=0) -> dict:
        days = config["days"]
        # A new installation: nothing has analyzed the tables yet.
        async with self.database(variant, days) as connections:
            arrived = spans[: config["cold_spans"]]
            cold = await self.load(variant, arrived, connections, None)
        async with self.database(variant, days) as connections:
            result = await self.measure(variant, spans, config, connections, repetition)
        return result | {"cold": cold}

    async def measure(self, variant, spans, config, connections, repetition) -> dict:
        conn = connections[0]
        days = config["days"]
        projects = generator.project_ids()
        result: dict = {}
        mark = time.perf_counter()
        phases: dict = {}

        def phase(name: str) -> None:
            nonlocal mark
            now = time.perf_counter()
            phases[name] = round(now - mark, 2)
            mark = now

        await conn.execute("CHECKPOINT")
        result["ingest"] = await self.load(
            variant, spans, connections, Statistics(variant, days)
        )
        phase("load")
        result["vacuum_after_load"] = await self.vacuum(conn, variant)
        result["size"] = await self.sizes(conn)
        phase("vacuum_and_size")
        result["reads"], result["plans"] = await self.reads(
            conn, variant, spans, config
        )
        phase("reads")
        result["dedup"] = await self.dedup_cost(conn, variant, spans, config)
        result["cases"] = await cases.deduplication(conn, connections[1], variant, days)
        await self.guard(conn)
        phase("dedup")
        await self.vacuum(conn, variant)
        result["retention"] = await self.retention(
            variant, spans, config, connections, projects, repetition
        )
        phase("retention")
        oldest = [s for s in spans if s.started_at < generator.day_start(1, days)]
        result["cases"] += await cases.expiry(conn, variant, oldest, days)
        result["vacuum_after_retention"] = await self.vacuum(conn, variant)
        result["size_after_retention"] = await self.sizes(conn)
        markers = await conn.fetchrow(
            "SELECT count(*), pg_total_relation_size('deleted_spans') "
            "FROM deleted_spans"
        )
        result["markers"] = {
            "rows": markers[0],
            "bytes_per_row": round(markers[1] / max(markers[0], 1), 1),
        }
        phase("final")
        result["phase_seconds"] = phases
        return result

    async def load(self, variant, spans, connections, statistics) -> dict:
        """Ingest ``spans``; ``statistics`` is None for a load without ANALYZE.

        Writers stop at each point where the tables grew enough, so ANALYZE runs
        at the same places in every layout and outside the measured time.
        """
        queue = generator.batches(spans, ops.BATCH)[::-1]
        latencies: list[float] = []
        accepted = dispatched = point = 0
        seconds = 0.0

        async def writer(conn) -> None:
            nonlocal accepted, dispatched
            while queue and (statistics is None or dispatched < point):
                batch = queue.pop()
                dispatched += len(batch)
                if statistics is not None:
                    statistics.add(batch)
                begin = time.perf_counter()
                outcome = await ops.ingest(conn, variant, batch)
                latencies.append(time.perf_counter() - begin)
                accepted += outcome["accepted"]
                if len(latencies) % 200 == 0:
                    await self.guard(conn)

        wal = await ops.lsn(connections[0])
        while queue:
            point = max(point, dispatched + 1)
            begin = time.perf_counter()
            async with asyncio.TaskGroup() as group:
                for conn in connections:
                    group.create_task(writer(conn))
            seconds += time.perf_counter() - begin
            if statistics is not None:
                await statistics.run(connections[0])
                point = accepted + 50 + accepted // 10
        cases.check(accepted == len(spans), "every generated span was stored once")
        reads = await index_reads(connections)
        excessive = excessive_reads(reads, accepted)
        if excessive and statistics is not None:
            # With statistics this means the figures are not about the layout.
            raise Stop(f"reads per span in {variant}: {excessive}")
        if excessive:
            print(f"warning: {variant} without statistics: {excessive}", flush=True)
        fifth = max(len(latencies) // 5, 1)
        return {
            "index_reads": reads,
            "reads_per_span": round(
                max(v["read"] for v in reads.values()) / accepted, 1
            ),
            "first_fifth_ms": round(stats.percentile(latencies[:fifth], 50) * 1000, 3),
            "last_fifth_ms": round(stats.percentile(latencies[-fifth:], 50) * 1000, 3),
            "analyze_seconds": round(statistics.seconds, 3) if statistics else 0,
            "analyze_runs": statistics.runs if statistics else 0,
            "spans": accepted,
            "seconds": round(seconds, 2),
            "spans_per_second": round(accepted / seconds),
            "wal_bytes": await ops.wal_since(connections[0], wal),
            "batch_seconds": latencies,
        }

    async def vacuum(self, conn, variant) -> dict:
        result = {}
        targets = {"spans": ["spans"], "derived": ["derived"]}
        if variant == "range":
            leaves = [
                record[0]
                for record in await conn.fetch(
                    "SELECT relid::text FROM pg_partition_tree('spans') "
                    "WHERE isleaf ORDER BY 1"
                )
            ]
            # Vacuuming the parent would also give it statistics that autovacuum
            # never collects.
            targets["spans"] = leaves
            targets["span_keys"] = ["span_keys"]
            # What routine maintenance touches: the partition still being written.
            targets["newest_partition"] = leaves[-1:]
        for name, tables in targets.items():
            begin = time.perf_counter()
            for table in tables:
                await conn.execute(f"VACUUM (ANALYZE) {table}")
            result[name] = round(time.perf_counter() - begin, 4)
        return result

    async def sizes(self, conn) -> dict:
        result = {}
        for table in ("spans", "span_keys", "derived"):
            if await conn.fetchval("SELECT to_regclass($1)", table) is None:
                continue
            relations = (
                "SELECT $1::regclass AS id UNION "
                "SELECT relid FROM pg_partition_tree($1::regclass)"
            )
            row = await conn.fetchrow(
                "SELECT sum(pg_table_size(id))::bigint, "
                f"sum(pg_indexes_size(id))::bigint FROM ({relations}) r",
                table,
            )
            indexes = await conn.fetch(
                "SELECT coalesce(pg_partition_root(indexrelid), indexrelid)"
                "::regclass::text, sum(pg_relation_size(indexrelid))::bigint "
                f"FROM pg_index WHERE indrelid IN ({relations}) GROUP BY 1",
                table,
            )
            result[table] = {
                "table_bytes": row[0],
                "index_bytes": row[1],
                "indexes": {name: size for name, size in indexes},
            }
        return result

    async def reads(self, conn, variant, spans, config):
        days, expired = config["days"], config["expired_days"]
        warmup = config["read_warmup"]
        plan = read_plan(spans, days, expired, warmup + config["read_samples"])
        samples, shapes = {}, {}
        for name, query in READS.items():
            latencies, rows = [], 0
            for index, arguments in enumerate(plan[name]):
                begin = time.perf_counter()
                records = await conn.fetch(query, *arguments)
                if index >= warmup:
                    latencies.append(time.perf_counter() - begin)
                    rows += len(records)
            samples[name] = {"seconds": latencies, "rows": rows}
            explain = await conn.fetchval(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", *plan[name][-1]
            )
            partitions = days if variant == "range" else 0
            shapes[name] = plan_shape(json.loads(explain), partitions)
            # asyncpg reuses prepared statements, so PostgreSQL may switch to a
            # generic plan, which prunes at run time instead of when planning.
            await conn.execute(f"PREPARE shape AS {query}")
            await conn.execute("SET plan_cache_mode = force_generic_plan")
            explain = await conn.fetchval(
                "EXPLAIN (ANALYZE, FORMAT JSON) "
                f"EXECUTE shape({literals(plan[name][-1])})"
            )
            await conn.execute("RESET plan_cache_mode")
            await conn.execute("DEALLOCATE shape")
            shapes[f"{name} (generic)"] = plan_shape(json.loads(explain), partitions)
            await self.guard(conn)
        return samples, shapes

    async def dedup_cost(self, conn, variant, spans, config) -> dict:
        rng = random.Random(f"{generator.SEED}:dedup")
        days, expired = config["days"], config["expired_days"]
        count = config["dedup_batches"]
        retained = [
            batch
            for batch in generator.batches(spans, ops.BATCH)
            if len(batch) == ops.BATCH
            and min(s.started_at for s in batch) >= generator.day_start(expired, days)
        ]
        existing = rng.sample(retained, min(count, len(retained)))

        def fresh(first_day, last_day):
            project = rng.choice(generator.project_ids())
            day = generator.day_start(rng.randrange(first_day, last_day), days)
            start = day + timedelta(seconds=rng.uniform(0, 86_000))
            trace = generator.uuid(rng)
            return [
                generator.make_span(rng, project, trace, None, start)
                for _ in range(ops.BATCH)
            ]

        workloads = {
            "new_recent": [fresh(days - 1, days) for _ in range(count)],
            "new_late": [fresh(expired, days - 1) for _ in range(count)],
            "duplicate": existing,
            "conflict": [
                [
                    batch[0]._replace(fingerprint=generator.fingerprint("other")),
                    *batch[1:],
                ]
                for batch in existing
            ],
            "conflict_moved": [
                [cases.moved(batch[0], timedelta(days=-1)), *batch[1:]]
                for batch in existing
            ],
        }
        result = {}
        for name, batches in workloads.items():
            latencies = []
            for batch in batches:
                begin = time.perf_counter()
                try:
                    outcome = await ops.ingest(conn, variant, batch)
                    expected = 0 if name == "duplicate" else ops.BATCH
                    cases.check(outcome["accepted"] == expected, name)
                    cases.check(not name.startswith("conflict"), name)
                except ops.Conflict:
                    cases.check(name.startswith("conflict"), name)
                latencies.append(time.perf_counter() - begin)
            result[name] = latencies
            await self.guard(conn)
        return result

    async def retention(
        self, variant, spans, config, connections, projects, repetition
    ) -> dict:
        """Expire the oldest days: the first half quiet (WAL), the rest under load."""
        conn = connections[0]
        days, expired = config["days"], config["expired_days"]
        quiet = expired // 2
        steps = []

        async def expire(day: int) -> None:
            # Later days hold more spans, so repetitions swap which day is which.
            method = "delete"
            if variant == "range":
                method = ("drop", "detach")[(day + repetition) % 2]
            step = await ops.expire_day(conn, variant, projects, day, days, method)
            step["under_load"] = day >= quiet
            steps.append(step)
            # Autovacuum would analyze the growing markers; outside the figures.
            await conn.execute("ANALYZE deleted_spans")
            await self.guard(conn)

        for day in range(quiet):
            await conn.execute("CHECKPOINT")
            await expire(day)

        probes = Probes(variant, spans, config)
        await probes.start(connections[1:])
        try:
            await asyncio.sleep(config["baseline_seconds"])
            baseline = probes.take()
            for day in range(quiet, expired):
                await expire(day)
            during = probes.take()
        finally:
            await probes.stop()

        remaining = await conn.fetchval(
            "SELECT count(*) FROM spans WHERE started_at < $1",
            generator.day_start(expired, days),
        )
        cases.check(remaining == 0, "expired days are empty")
        keys = "span_keys" if variant == "range" else "spans"
        orphans = await conn.fetchval(
            f"SELECT count(*) FROM derived d LEFT JOIN {keys} k "
            "USING (project_id, span_id) WHERE k.span_id IS NULL"
        )
        cases.check(orphans == 0, "no derived row outlives its span")
        return {"steps": steps, "baseline": baseline, "during": during}


class Probes:
    """A reader, a writer and a reader that keeps its transaction open 200 ms."""

    def __init__(self, variant, spans, config) -> None:
        self.variant, self.config = variant, config
        self.plan = read_plan(spans, config["days"], config["expired_days"], 500)
        self.samples: dict = {"read": [], "write": []}
        self.done = False

    async def start(self, connections) -> None:
        reader, writer, holder = connections
        self.tasks = [
            asyncio.create_task(self._loop("read", self._read, reader)),
            asyncio.create_task(self._loop("write", self._write, writer)),
            asyncio.create_task(self._loop(None, self._hold, holder)),
        ]

    async def _loop(self, name, operation, conn) -> None:
        number = 0
        while not self.done:
            begin = time.perf_counter()
            await operation(conn, number)
            if name:
                self.samples[name].append(time.perf_counter() - begin)
            number += 1
            await asyncio.sleep(0.002)

    async def _read(self, conn, number) -> None:
        kind = ("range_hour", "trace")[number % 2]
        await conn.fetch(READS[kind], *self.plan[kind][number % 500])

    async def _write(self, conn, number) -> None:
        rng = random.Random(f"{generator.SEED}:probe:{number}")
        days = self.config["days"]
        start = generator.day_start(days - 1, days) + timedelta(hours=12)
        project = generator.project_ids()[number % generator.PROJECTS]
        trace = generator.uuid(rng)
        batch = [
            generator.make_span(rng, project, trace, None, start) for _ in range(20)
        ]
        await ops.ingest(conn, self.variant, batch)

    async def _hold(self, conn, number) -> None:
        async with conn.transaction():
            await conn.fetchval("SELECT span_id FROM spans LIMIT 1")
            await conn.execute("SELECT pg_sleep(0.2)")
        await asyncio.sleep(0.05)

    def take(self) -> dict:
        taken, self.samples = self.samples, {"read": [], "write": []}
        return taken

    async def stop(self) -> None:
        self.done = True
        await asyncio.gather(*self.tasks)


async def execute(bench: Bench, config: dict, report: dict) -> None:
    report["settings"] = await bench.settings()
    days = config["days"]
    warm = config | {
        "spans": config["spans"] // 10,
        "cold_spans": config["cold_spans"] // 10,
        "read_warmup": 0,
        "read_samples": 10,
        "dedup_batches": 2,
        "baseline_seconds": 0.2,
    }
    if config["warmup_pass"]:
        for variant in schema.VARIANTS:  # discarded
            await bench.run(variant, generator.spans(warm["spans"], days), warm)
    spans = generator.spans(config["spans"], days)
    for repetition in range(config["repetitions"]):
        for variant in order(repetition):
            result = await bench.run(variant, spans, config, repetition)
            report["runs"].append(
                {"repetition": repetition, "variant": variant} | result
            )
            first = report["runs"][0]["reads"]
            cases.check(
                all(result["reads"][n]["rows"] == first[n]["rows"] for n in READS),
                "every layout answers the reads with the same number of rows",
            )
            print(
                f"{repetition} {variant}: {result['phase_seconds']}",
                flush=True,
            )


def summarize(report: dict) -> dict:
    """Pooled percentiles with the range of the per-repetition medians."""
    summary: dict = {}
    for variant in schema.VARIANTS:
        runs = [run for run in report["runs"] if run["variant"] == variant]
        if not runs:
            continue

        def timing(select, runs=runs) -> dict:
            per_run = [select(run) for run in runs]
            pooled = [value for values in per_run for value in values]
            medians = [stats.percentile(v, 50) * 1000 for v in per_run if v]
            return stats.summarize(pooled, scale=0.001) | {
                "median_spread": stats.spread([round(m, 3) for m in medians])
            }

        def figure(select, runs=runs) -> dict:
            return stats.spread([select(run) for run in runs])

        steps = [run["retention"]["steps"] for run in runs]
        methods = sorted({step["method"] for group in steps for step in group})
        retention = {}
        for method in methods:
            chosen = [s for group in steps for s in group if s["method"] == method]
            quiet = [s for s in chosen if not s["under_load"]]
            ddl: dict = {}
            for step in chosen:
                for statement, seconds in step["ddl"].items():
                    ddl.setdefault(statement, []).append(round(seconds * 1000, 2))
            retention[method] = {
                "days": len(chosen),
                "spans_removed": sum(s["removed"] for s in chosen),
                "seconds": stats.spread([round(s["seconds"], 3) for s in chosen]),
                "wal_bytes_per_span": stats.spread(
                    [round(s["wal_bytes"] / max(s["removed"], 1)) for s in quiet]
                ),
                "wal_ddl_bytes": stats.spread(
                    [s["wal_bytes"] - s["wal_rows_bytes"] for s in quiet]
                ),
                "batch_ms": stats.summarize(
                    [v for s in chosen for v in s["batches"]], scale=0.001
                ),
                # Few samples, so every value is kept. Includes the lock wait.
                "ddl_ms": ddl,
            }
        summary[variant] = {
            "repetitions": len(runs),
            "ingest_spans_per_second": figure(
                lambda r: r["ingest"]["spans_per_second"]
            ),
            "ingest_wal_bytes": figure(lambda r: r["ingest"]["wal_bytes"]),
            "analyze_seconds": figure(lambda r: r["ingest"]["analyze_seconds"]),
            "analyze_runs": figure(lambda r: r["ingest"]["analyze_runs"]),
            "reads_per_span": figure(lambda r: r["ingest"]["reads_per_span"]),
            "first_fifth_ms": figure(lambda r: r["ingest"]["first_fifth_ms"]),
            "last_fifth_ms": figure(lambda r: r["ingest"]["last_fifth_ms"]),
            "cold": {
                key: figure(lambda r, k=key: r["cold"][k])
                for key in (
                    "spans_per_second",
                    "reads_per_span",
                    "first_fifth_ms",
                    "last_fifth_ms",
                )
            },
            "ingest_batch_ms": timing(lambda r: r["ingest"]["batch_seconds"]),
            "reads_ms": {
                name: timing(lambda r, n=name: r["reads"][n]["seconds"])
                for name in READS
            },
            "rows_read": {name: runs[0]["reads"][name]["rows"] for name in READS},
            "plans": runs[0]["plans"],
            "dedup_ms": {
                name: timing(lambda r, n=name: r["dedup"][n])
                for name in runs[0]["dedup"]
            },
            "cases": runs[0]["cases"],
            "retention": retention,
            "probes_ms": {
                window: {
                    name: timing(lambda r, w=window, n=name: r["retention"][w][n])
                    for name in ("read", "write")
                }
                for window in ("baseline", "during")
            },
            "size_bytes": {
                table: {
                    key: figure(lambda r, t=table, k=key: r["size"][t][k])
                    for key in ("table_bytes", "index_bytes")
                }
                for table in runs[0]["size"]
            },
            "index_bytes": {
                name: size
                for table in runs[0]["size"].values()
                for name, size in table["indexes"].items()
            },
            "spans_bytes_after_retention": figure(
                lambda r: sum(
                    r["size_after_retention"]["spans"][k]
                    for k in ("table_bytes", "index_bytes")
                )
            ),
            "vacuum_seconds": {
                when: {
                    name: figure(lambda r, w=when, n=name: r[w][n])
                    for name in runs[0][when]
                }
                for when in ("vacuum_after_load", "vacuum_after_retention")
            },
            "marker_bytes_per_row": figure(lambda r: r["markers"]["bytes_per_row"]),
        }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--quick", action="store_true", help="seconds, not evidence")
    parser.add_argument("--pg-bin")
    parser.add_argument("--url", help="loopback PostgreSQL 16 superuser URL")
    args = parser.parse_args()
    if args.out.resolve().is_relative_to(environment.ROOT):
        parser.error("--out must be outside the repository")
    config = QUICK if args.quick else FULL
    report: dict = {
        "environment": environment.capture(),
        "quick": args.quick,
        "config": config,
        "writers": WRITERS,
        "seed": generator.SEED,
        "runs": [],
        "stopped": None,
    }

    def go(url: str, directory: Path) -> None:
        bench = Bench(url, config, directory)
        try:
            asyncio.run(execute(bench, config, report))
        except* Stop as group:
            report["stopped"] = str(group.exceptions[0])
        report["total_seconds"] = round(time.perf_counter() - bench.started, 1)

    if args.url:
        database_url(args.url, "postgres")
        go(args.url, Path.cwd())
    else:
        with Cluster(args.pg_bin) as cluster:
            url = cluster.url("postgres", cluster.password, "postgres")

            async def configure() -> None:
                conn = await Bench(url, config, cluster.directory).connect()
                for name, value in SETTINGS.items():
                    await conn.execute(f"ALTER SYSTEM SET {name} = '{value}'")
                await conn.close()

            asyncio.run(configure())
            cluster.stop()
            cluster.start()
            go(url, cluster.directory)
    report["summary"] = summarize(report)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"stopped={report['stopped']} seconds={report['total_seconds']}")


if __name__ == "__main__":
    main()
