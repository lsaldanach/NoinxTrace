# Load harness

Local measurements of SDK overhead and server behavior under load. Results and
their limits are in the [capacity report](../docs/CAPACITY.md).

The harness only uses loopback addresses, synthetic data and a PostgreSQL
cluster it creates and removes itself. It calls no provider. It adds no
dependency: use the module virtual environments after `uv sync`. Run from the
repository root, one command at a time, on an otherwise idle machine.

```sh
# SDK: a few minutes, or a few seconds with --quick.
packages/sdk/.venv/bin/python -B -m benchmarks.sdk --out /tmp/sdk.json
# Server: about 10 minutes. Needs PostgreSQL 16 binaries.
apps/server/.venv/bin/python -B -m benchmarks.server \
    --pg-bin /usr/lib/postgresql/16/bin --out /tmp/server.json
```

On Windows the interpreters are under `.venv\Scripts`. `NOINXTRACE_PG_BIN` can
replace `--pg-bin`. Keep `--out` outside the repository. The server run stops a
scenario early on memory (1 GiB), free disk (under 2 GiB), database size
(1 GiB) or a 90% error rate, except during the planned outage.

| Module | Role |
| --- | --- |
| `environment.py` | Machine description and process memory, without user or host names |
| `distributions.py` | Seeded synthetic inputs |
| `stops.py` | Stop conditions |
| `stats.py` | Percentiles, withheld when the sample is too small |
| `loopback.py` | URL guard |
| `cluster.py` | Throwaway PostgreSQL 16 cluster |
| `sdk.py`, `stub.py` | SDK modes and the ingest double |
| `server.py` | Mixed load and recovery |
| `fk_plan.py` | Rows read per ingested span, to detect a stale foreign key plan |

## Foreign key plans

Run the fresh-install baseline and default autovacuum cases with the server
interpreter and PostgreSQL 16 binaries:

```sh
python -B -m benchmarks.fk_plan --pg-bin <bin> --out <file> --scenarios new autovacuum
```

The harness ingests through the application and reports PostgreSQL index entries
and sequential rows read per span. Machine load can affect ingest pacing and
when autoanalyze is observed. `--scenarios` also selects restores and candidate
changes to the disposable database. The full run includes quadratic cases and
can take a long time. See [results and limits](../docs/OPERATIONS.md#planner-statistics-after-installing).

Unit tests are in `scripts/test_benchmarks.py` and `scripts/test_fk_plan.py`, run
by CI with the other script tests.
