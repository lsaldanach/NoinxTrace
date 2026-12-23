# Span partitioning experiment

Compares layouts of `spans` for the
[partitioning decision](../../docs/ARCHITECTURE.md#d9--time-partitioning-for-spans).
The recorded run is in [RESULTS.md](RESULTS.md).
It creates its own databases, uses synthetic spans with a fixed seed and only
connects to loopback. It changes no migration.

| Layout | Tables and indexes |
| --- | --- |
| `current` | The schema measured, as of `0014_encryption`: primary key, a second unique index on the same columns and three btree indexes |
| `current_no_uq` | `current` without the second unique index, so that `brin` differs from it in the time index alone |
| `brin` (A) | `current_no_uq` with a BRIN on `started_at` instead of the time btree |
| `range` (B) | One partition per day by `started_at`, the three btree indexes, and an unpartitioned `span_keys` table that owns `(project_id, span_id)` |

## Run

From the repository root, on an idle machine, with the server environment and
PostgreSQL 16 binaries. It takes about 12 minutes, or about one with `--quick`.
Keep `--out` outside the repository.

```sh
apps/server/.venv/bin/python -B -m benchmarks.partitioning.runner \
    --pg-bin /usr/lib/postgresql/16/bin --out /tmp/partitioning.json
apps/server/.venv/bin/python -B -m benchmarks.partitioning.report \
    /tmp/partitioning.json > benchmarks/partitioning/RESULTS.md
```

`--url postgresql://postgres:<password>@127.0.0.1:<port>/postgres` uses a
disposable server you started instead, such as a local container. Other hosts,
names and query options are refused. The runner then records its settings but
does not change them.

A run stops early on memory (1 GiB in the runner), free disk (under 2 GiB),
database size (1 GiB) or 25 minutes. Only one database exists at a time. It also
stops if a load with statistics reads more than 10 index or table entries per
inserted span.

## Phases per layout and repetition

A tenth-size pass per layout is discarded first. Then four repetitions use a
balanced order of the layouts.

1. Ingest 20,000 spans into a database that is never analyzed, as a separate
   case.
2. Ingest 100,000 spans in single-project batches of 100 over 4 connections.
   Writers pause to `ANALYZE` each table that gained 50 rows plus 10%; that time
   is reported apart and left out of spans per second. Partitions are analyzed,
   the parent is not, as autovacuum does.
3. Vacuum, then measure table and index sizes.
4. Four reads: 50 warm-up and 300 measured queries each, plus the custom and
   generic plans.
5. Deduplication: 100 batches each of new, late, duplicate, conflicting and
   changed-start retries, then the correctness assertions.
6. Retention of the 4 oldest of 16 days: two days quiet, for WAL, and two with
   a reader, a writer and a 200 ms read transaction running.
7. Retry assertions on expired spans, vacuum and sizes again.

## What it does not cover

The traces table and its foreign key, trace aggregates, check constraints,
encrypted values, search and price indexes on derived rows, the application's
own code, autovacuum (off; `ANALYZE` and vacuum run at fixed points, so its
delay and interference are not measured), replicas and data larger than memory.

A first measurement was discarded because it favoured partitioning. Connections
that ran their first foreign key check on an empty `spans` table cached a plan
that filters by project only, and kept it as the table grew. `ANALYZE` or a new
connection replaces that plan. The load without statistics keeps this case visible.
