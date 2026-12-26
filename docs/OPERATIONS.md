# Operations and sustainability

[Roadmap](ROADMAP.md) · [Design](ARCHITECTURE.md) · [Security](THREAT-MODEL.md)

The initial target is a single operator-managed host with PostgreSQL as the only stateful service. A first [capacity report](CAPACITY.md) measures SDK overhead, load and recovery on one machine. Operating cost, availability and behavior on a deployed host remain unmeasured.

## Set limits before testing

| Resource | Budget to set | Behavior at the limit |
| --- | --- | --- |
| SDK | Event size, queue items and bytes, batch age, retry and shutdown deadlines | Drop and count without waiting for queue space |
| HTTP | Body size, nesting, request duration, project and global concurrency | Reject early with safe reasons and backoff hints |
| Database | Pool size, overflow, acquire, lock and statement timeouts, disk reserve | Shed excess work, protect migration and recovery access |
| Runner | Project backlog, worker slots, lease duration, per-run tokens, time and spending | Defer or refuse work, keep unknown outcomes reserved |
| Dashboard | Date window, page size, graph nodes, search term length | Paginate or require narrower filters |

Compute peak database demand as the sum of each process count times its maximum pool and overflow, plus dedicated worker, migration and administrative connections. Keep headroom below the configured database maximum. Include rolling upgrades. Do not count a shared pool twice.

Estimate daily storage from accepted spans per day times measured bytes per span including indexes, plus jobs and derived results. Multiply by each class's retention, then budget for WAL, maintenance headroom and backups separately. Track provider costs separately from hosting. An unknown price cannot authorize an unbounded request.

Use the [provider guide](PROVIDERS.md) to set project budgets and enable or
disable replay and judging through schema-owner commands.

## Run more than one API instance

API replicas share state only through PostgreSQL. Ingest keys and sessions are
read on every request, so a revocation applies to the next request on every
replica. These limits are deployment-wide:

| Limit | Where it lives |
| --- | --- |
| Project and key ingest quotas | `ingest_quota_buckets` rows, timed by the database clock |
| Ingest requests in flight (`NOINXTRACE_INGEST_MAX_IN_FLIGHT`), and one project's quarter of it | Transaction advisory locks |
| Searches per project, 2 by default | Transaction advisory locks |
| Replay previews and evaluation submissions: 2 per operator and project, 4 of each in total; a judge request takes an evaluation slot while its body is read | Transaction advisory locks |
| Replay and judge dispatches together, 4 in total and 2 per operator and project | Unexpired `dispatching` jobs |
| Login failures, job budgets and stored run limits | Existing tables |

Adding replicas therefore adds availability and CPU, not allowance. Raise
`NOINXTRACE_INGEST_MAX_IN_FLIGHT` if the combined ingest concurrency must grow.
One project can hold at most `max(1, MAX_IN_FLIGHT // 4)` ingest requests in
flight, 8 by default, whatever keys it uses. The share is taken before the
global slot and the quota, so a slow or flooding project leaves room for the
others. A request above the share gets `503 temporarily_unavailable` with
`Retry-After: 5`, even when the deployment is otherwise idle and even if its
quota would have answered `429`. **A deployment with a single project is
therefore limited to a quarter of the setting.** Raise the setting to about four
times the concurrency that project needs and size PostgreSQL to match. Four or
more projects can together still fill the global limit.

The totals of 4 previews and 4 evaluation submissions are fixed. Slow uploads
can use them up, until the read deadline (5 seconds for a preview,
`NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS` for a submission); others then get
`429` with `Retry-After: 1`. Neither can take connections reserved for ingest.

Some bounds protect one process and stay local: password hashing, metrics
scrapes and evaluation threads. Give every API and runner process the same
settings.

A slot is freed when its transaction ends, including when the process exits and
its connection closes. If a host disappears without closing connections, the
slot stays held until PostgreSQL notices; set the server's TCP keepalive
settings. A replay marker left by a dead process keeps its share until the
60 second lease expires and is never sent again. If PostgreSQL cannot record a
quota or slot, the request is refused.

### Test stack

`docker-compose.replicas.yml` adds a second API container, one runner and a
round-robin TCP entry on `127.0.0.1:8002`. The entry is for local tests only.
The `migrate` service stays the single migration owner, and the dashboard keeps
using the first API container. After `make secrets`:

```sh
docker compose -f docker-compose.yml -f docker-compose.replicas.yml up --build --detach --wait
```

Set `NOINXTRACE_EVALUATION_AUTOSTART=false` on every API when a separate
`python -m app.evaluation.worker` process runs evaluations. Without a runner,
queued runs stay queued. `make test-replicas` checks races, limits, revocation
and the runner with two API processes and one PostgreSQL, without Docker.

The replica profile started on 2026-12-23 at `4aa2446` in the
[verified Compose environment](LOCAL-COMPOSE.md#verified-walkthrough). `api`,
`api-replica`, `runner`, `entry` and `dashboard` were running, with healthy
status where a health check was defined. `/readyz` returned HTTP 200 on four
requests through `127.0.0.1:8002`. Runner evaluations and Compose connection
measurements were outside this check. The counts below come from the process tests.

**Gap: the runner has no role of its own.** It connects as
`noinxtrace_runtime`, like the API, and so can also write sessions, ingest keys
and `principals.password_hash`, which it does not need. A compromised runner can
do what a compromised API can. See [known gaps](HARDENING.md#6-known-gaps).

### Known limitation: expired replay markers

A replay whose process died stays in `dispatching`, and its status reads
`uncertain` once the lease expires. It no longer counts against the replay
slots, but nothing calls the job recovery for replay, so its reserved budget
stays held. This predates replica support.

The opt-in [model judge](../apps/server/app/evaluation/README.md#model-judge)
behaves the same way. Its unresolved marker also blocks another send for that
case of that run. Follow [uncertain job recovery](PROVIDERS.md#uncertain-jobs).

### Connection arithmetic

Each API process has two pools:

- Requests: 5 plus 10 overflow, so at most 15.
- Slots: at most `NOINXTRACE_INGEST_MAX_IN_FLIGHT` + 8, keeping up to 16 open.
  Ingest, evaluation submission and replay preview hold one of these for the
  whole request.

The runner uses at most 2. With the default of 32 in flight, one API process can
open 55 connections. Two replicas plus one extra during a rolling upgrade could
open 165, above PostgreSQL's default `max_connections` of 100. The replica file
sets 8 in flight: 31 per API, 62 for two, 93 during an upgrade, 95 with the
runner. That leaves little room under 100 for migration and administration;
raise `max_connections` before running a third API. Because the slots are
shared, the per-process maximum is rarely reached, but size for it. The `noinxtrace-api`, `noinxtrace-admission` and
`noinxtrace-runner` application names separate them in `pg_stat_activity`. The
in-use connection metric covers the request pool only.

Observed in the process tests with two API processes, summed over both. These
are samples of small synthetic loads, not peaks or capacity figures:

| Moment | Slot pools | Request pools | Runner |
| --- | --- | --- | --- |
| Concurrent identical batches, highest sample | 6 | 6 | none |
| Two ingest slots held | 3 | 3 | none |
| After a run finished by the runner | 2 | 2 | 1 |

Readiness requires the exact schema revision. During an upgrade that migrates
the schema, replicas of the previous version report unready, so plan for a short
interruption instead of a rolling upgrade.

### PgBouncer in transaction mode

PgBouncer is optional and has **not been tested** with this project. Every
advisory lock is transaction-scoped and every timeout uses `SET LOCAL`; the only
session value sent is `application_name`, which PgBouncer tracks. asyncpg uses
named prepared statements, so require PgBouncer 1.21 or later with
`max_prepared_statements` above zero (for example 200). Without that setting,
do not use transaction mode. Run migrations directly against PostgreSQL.

A slot is an open transaction, so it pins one server connection while the same
request asks for another to do its work. A server pool that is too small stalls
requests until they time out. Give the pool at least:

`MAX_IN_FLIGHT + 8` (slots) + 15 per API process (their request pools) + 2 per
runner, plus a few for refused requests, which use one briefly.

With the default of 32 and two APIs that is 72 or more, well above PgBouncer's
`default_pool_size` of 20.

The slot transaction stays idle for as long as its request runs.
PgBouncer's `idle_transaction_timeout`, or PostgreSQL's
`idle_in_transaction_session_timeout` (with or without PgBouncer), set below the
longest request duration ends it early. The request continues, but its slot is
free for another, so the limit no longer holds. Leave both at 0 or well above the
body timeout plus processing time.

## Observe the service

Use `GET /healthz` for liveness (200 `ok`, no database connection) and
`GET /readyz` to gate traffic (200 `ready`, or 503 `unavailable`). Readiness
checks the current Alembic revision through the API's database pool.
After migration, grant the runtime role read access to the revision table,
using the role name from your deployment:

```sql
GRANT SELECT ON public.alembic_version TO noinxtrace_runtime;
```

The operator listener is off by default. Set `NOINXTRACE_METRICS_PORT=9101` to
enable it on `127.0.0.1`. Scrape the listener directly from the same host:

```sh
curl --noproxy '*' --fail http://127.0.0.1:9101/metrics
```

Keep the listener off the public network and out of the dashboard/API proxy.
To use a separate private interface, explicitly set `NOINXTRACE_METRICS_HOST`
to its RFC 1918 or IPv6 unique-local address and restrict network access to the
scraper. The listener serves plain HTTP and expects the bound IP and port in
the Host header.
When enabled, each API process needs its own socket and scrape target. Counters
reset when that process restarts.

Watch ingest rejection rates by contract code, accepted and duplicate span
rates, request duration, pool checkout time and the in-use connection gauge.
Request duration and pool checkout time export counts and cumulative seconds.
The persisted job service (NT-21) is available. The operator listener does not export oldest queued job age yet. For a manual check, measure the time since the earliest `created_at` in `public.jobs` with `state = 'queued'`.

## Capacity experiment

1. Record revision, hardware, limits, PostgreSQL version, pool sizes, dataset distribution, prompt capture policy and evaluator mix. Use synthetic data and local provider doubles only.
2. Compare an identical caller with instrumentation disabled, metadata only and approved content. Repeat under slow API, offline API, full queue and recovery. Measure added time, memory, losses and application outcomes.
3. Exercise steady ingestion, bursts, duplicate retries, read-heavy exploration and concurrent jobs. Include a noisy project and a quiet project. Bound duration and concurrency in advance. Stop on memory or disk limits, sustained errors, unauthorized egress or an isolation failure.
4. Report attempts, successes, drops, errors and timeouts separately. Include window, sample count, warm-up, percentile method, p50/p95/p99, pool wait, lock time, oldest job, CPU, memory, database growth and drain time. Mark insufficient samples.
5. Agree on an operating envelope from the measured results. Re-run on material changes. Publish the tested configuration with every performance claim.

The [load harness](../benchmarks/README.md) covers part of this list. The [capacity report](CAPACITY.md) states what it did not measure.

| Observed pressure | First response | When to revisit architecture |
| --- | --- | --- |
| Slow filtered reads | Inspect representative query plans, bound ranges and compare targeted indexes | Sustained contention after tuning warrants a read model review |
| Job lag harms API latency | Cap concurrency, split budgets and isolate CPU-heavy work | Separate the runner process if interference persists |
| Expiry creates long locks | Short batched deletes, index review and vacuum monitoring | Keep one table ([D9](ARCHITECTURE.md#d9--time-partitioning-for-spans)). Past its thresholds, re-run the [partitioning experiment](../benchmarks/partitioning/README.md) at that volume. Partitions still need batched deletion of markers, keys and derived rows |
| Provider outage | Pause new dispatch, surface unknown results and protect reservations | Evaluate alternatives only with matching authorization and cost limits |

### Planner statistics after installing

A new installation can keep a plan that scans a whole project's spans during ingestion. Keep autovacuum enabled and check both `spans` and `traces` if startup ingestion stays slow. Running `ANALYZE` or `VACUUM (ANALYZE)` on empty tables made scans worse in this test. If automatic analysis is disabled or delayed, consider refreshing statistics on both populated tables and check whether the reads fall. The tests establish no row threshold for manual analysis.

The [harness](../benchmarks/README.md#foreign-key-plans) sent batches of 20 model spans through the application pools to one project with text search, on PostgreSQL 16 with schema revision `0015_drop_span_unique`. Each figure is a counter increase divided by the spans inserted in that interval. The index total sums `idx_tup_read` for `ix_spans_*` and `pk_spans`. Sequential reads use `seq_tup_read`, reported separately for each table.

With autovacuum off, the cells show `spans` index reads per inserted span, with sequential `spans` reads shown separately where present. The serial baseline and forced custom plans ran twice. Every other case, including each restore size and treatment, ran once.

| Case | First 1,000 spans | Next 4,000 spans |
| --- | --- | --- |
| Serial baseline | 751.80–862.20 | 4,389.50–4,409.60 |
| Eight concurrent requests | 891.32 | 591.05 |
| `ANALYZE` or `VACUUM (ANALYZE)` on empty tables | 24.40 index, 1,481.92–1,483.17 sequential | 150.50 index, 8,977.70–8,985.17 sequential |
| Connections recycled at 1,000 spans | 841.80 | 2,622.05 |
| Forced custom plans | 742.20–850.20 | 455.36–464.06 |
| Added unique index on `(span_id, project_id)` | 25.50 | 150.50 |

One baseline continued to 20,000 spans and read 19,875.88 index entries per span in the final 15,000-span interval, consistent with quadratic total work. The added index read 3 more entries per span in each interval, outside the index total shown above. Existing index reads still grew with table size.

**With autovacuum.** At a target of 100 spans/s for 180 s, both the default run and the run with a 1,000-row `spans` analyze threshold and zero scale factor first showed a `spans` autoanalyze in the 30 s sample. The next full interval showed 4 `spans` index reads per span. Meanwhile, `seq_scan:traces` rose from about 190–197 to 345–355 reads per span across the intervals ending at 45–75 s. Those reads persisted in the 90 s interval, which first showed the second `spans` autoanalyze. From the 105 s sample onward, `traces` used about 1.05 primary-key index reads per span and recorded no sequential reads. In both runs the application kept running throughout.

**After restore.** A 20,000-span backup yielded 4 `spans` index reads per span in the first 1,000 new spans, with or without manual `ANALYZE`. With a 1,000-span backup and 1,000 then 3,000 new spans, index reads were 78.50 then 178.50 before any analysis. After waiting for autoanalyze (observed within 20 s), they were 3.00 then 3.28, plus 75.50 then 116.98 sequential `spans` reads. Both small-restore runs also had about 79 then 183 sequential `traces` reads per span.

NT-51 documents the startup behavior. The elevated reads cleared with default autovacuum, and the tests give no basis to adopt a server or schema change. These are read counts from one Windows machine with up to four clusters and other work running. Latency impact, faster ingestion, multiple projects, Linux, Compose, encrypted projects and retention remain unmeasured.

## Lifecycle and recovery

The operator sets finite retention before accepting traffic. Document separate windows for spans and search text, dataset revisions, replay inputs, results, audit metadata, deduplication markers and backups. Keep markers longer than accepted retry windows. Limit accepted event age. Purge on schedule and on authorized requests. Track progress and propagate deletion to derived records. Exclude expired data immediately from reads while cleanup completes.

### Retention and deletion

Nothing expires by itself. Upgrading deletes nothing and sets no boundary. Retention runs only when the operator runs the command, as the schema owner, once per project and data class. Schedule it from the host (cron or a systemd timer); NoinxTrace ships no scheduler.

```sh
python -m app.cli retention --project-id <uuid> --class <class> --days <this project's limit> [--batch-size 50] [--batches 1] --apply
```

With Compose, prefix it with `docker compose run --rm --no-deps migrate`. `--days` is required for every class except `deletions`, which takes none. There is no implicit age: always pass the limit of that project's own policy, because a shorter value removes data the policy keeps, and it cannot be undone.

| Class | Recommended starting days (minimum) | Age from | Removes |
| --- | --- | --- | --- |
| `traces` | 30 (1) | Trace start, or the last stored span for a start still in the future | Trace, spans, search text, usage estimates, replay jobs and results, captured dataset snapshots, and every evaluation run on a revision that captured from the trace, with its judge verdicts and settled judge jobs |
| `deletions` | none | — | The same, for traces marked through the API or by restore reconciliation |
| `datasets` | 90 (1) | Revision creation | Revision, cases, snapshots and its evaluation runs (with their judge verdicts and settled judge jobs), then datasets left without revisions |
| `evaluations` | 30 (1) | Run creation | Run, outputs, results, summary, job, judge verdicts and settled judge jobs, but never a run that another run still uses as its baseline |
| `jobs` | 30 (1) | Job creation | Settled jobs and their replay results. A run's own job and its judge jobs stay as long as the run does, so a verdict never goes before its run. Spent budget units stay counted |
| `markers` | 90 (90) | Completion of the deletion | Deletion markers older than both the age and the trace expiry boundary. Needs `traces` to have run |
| `audit` | 90 (1) | Event time | Retention events |

> **Baselines and CI.** The `evaluations` class keeps a baseline until every run that references it has expired. Deleting a trace (`deletions` or `traces`) and expiring traces or `datasets` do **not** wait: they remove every comparison built on that data, including newer runs and their baseline. A CI job that names a removed baseline then gets `409 conflict`, and `regress` on a removed or hidden run prints `No such run`. Create a new passing run and use it as the baseline.

Each batch is one transaction that holds the project's lifecycle lock, so ingestion and job writes for that project wait for it. Ingestion waits at most 2 seconds and then answers `503` with `Retry-After`, storing nothing. The refused request frees its in-flight slot, but the quota it consumed is not returned, so a client that retries during a long sweep can reach `429`. The lock is in PostgreSQL and applies to every API replica and runner; job and evaluation writes wait without that 2 second limit, and a waiting submission keeps its [shared slot](#run-more-than-one-api-instance). A run's judge jobs are deleted in the same batches before the run itself, at most `--batch-size` jobs per batch. A batch selects at most `--batch-size` (100 or fewer) traces' spans, jobs, snapshots, datasets, markers or events. Rows that hang from them go in the same transaction: a span's search text and usage estimate, a job's replay result, and a dataset revision's cases and snapshots (at most 50 each). An evaluation run is removed whole; a batch takes several only while their outputs and results fit in `--batch-size`, and one run alone can hold 50 outputs and 150 results. A trace needs several batches. The command stops when idle or after `--batches` (at most 10000); `Batch limit reached` means work remains. Repeating or interrupting it is safe. When a time limit cancels a batch, the command says so; nothing in that batch was applied, earlier batches stay, and a smaller `--batch-size` helps.

**What is hidden at once.** A trace marked for deletion, and a trace or dataset revision older than the boundary that a `traces` or `datasets` run set, disappears from reads before cleanup finishes. The boundary only moves forward and cannot be undone by a longer `--days`. Evaluation runs, jobs and audit events stay visible until removed.

**Deleting one trace.** A project admin sends `DELETE /v1/projects/{project_id}/traces/{trace_id}` with a session, allowed Origin and CSRF token. A 202 means the trace is marked and hidden. Its rows remain until a `deletions` run, so schedule that class often.

**Late delivery.** Spans of a marked trace, spans already deleted and spans that started before the trace boundary are acknowledged, discarded and counted as `duplicates`, so the rest of the batch is stored. The `noinxtrace_ingest_discarded_spans_total` metric counts them: watch it, because a client with a slow clock loses data this way. The same span ID twice in one batch with different content is still `409 span_conflict`.

**Exception after `markers`.** Once a deletion marker is purged, only the age boundary blocks that trace. A span of it whose `started_at` is at or after the boundary is accepted again. Ingestion rejects a `started_at` more than 24 hours ahead of the server clock, so a wrong client clock cannot stamp a span further into the future than that.

**Future starts.** A trace whose start is still ahead of the database clock never becomes older than the boundary. A `traces` run also expires it once its last stored span is older than the boundary. Until that run marks it, it stays readable by ID and in a matching time window.

**Local seed.** After a seeded trace is deleted or expired, running the seed again on the same database stops with `HTTP 409`. Seed an empty database instead.

**What remains.** Content-free dataset cases (source IDs and position), deletion markers (project, trace, span IDs, time, reason and, for API requests, the actor), and retention events (project, class, count, time, and the age and boundary applied). A `traces` or `datasets` run that moves the boundary records an event even when it removes nothing, and so does each `reconcile-deletion`. Dispatched and uncertain jobs are kept until settled; job rows hold no captured content. That includes a judge job whose run was deleted: it holds its reservation until it is reconciled, and the `jobs` class can remove it once settled. Accounts, sessions, ingest keys, ingest quota buckets (a project ID, a key's public ID, a counter and a time), prices and proxy logs are outside this command.

**Backups.** Live deletion does not reach backups. A deleted record survives in every copy taken before its cleanup until that copy expires, so the longest backup window is the real erasure delay. Keep backups for less than the `markers` age. Keep a record of markers outside the database and protect it like other operator records. Export it after each accepted deletion where you can, and at least as often as you back up:

```sql
SELECT project_id, trace_id FROM public.trace_deletions;
```

> **Window.** A deletion accepted after both the last export and the restored backup, and before the failure, is in neither. The trace **reappears** on restore, and nothing detects it. Keep the export interval as short as that risk allows, and after a restore ask project admins to repeat deletions requested since the last export.

After a restore, reconcile and drain **before the API starts**: every API instance and evaluation runner of the deployment, replicas included, must be stopped until then, and the runtime role should be unable to connect. Run `python -m app.cli quarantine-outbound --apply` so that no restored replay or judge job reaches a provider and both stay off, and `python -m app.cli revoke-key --project-id <uuid> --public-id <id> --apply` for every key revoked or rotated in your record. Then, for every recorded pair, and for every project in the record:

```sh
python -m app.cli reconcile-deletion --project-id <uuid> --trace-id <uuid> --apply
python -m app.cli retention --project-id <uuid> --class deletions --batches 10000 --apply
```

Repeat until it prints `Idle.` The restored age boundaries are those of the backup, so also run `traces` and `datasets` for every project with that project's own `--days`, again before the API starts. The [restore procedure](HARDENING.md#34-restore-into-isolation) shows the order.

| Failure | Operator action | Evidence before resuming |
| --- | --- | --- |
| Postgres unavailable | Mark readiness false, return bounded transient failures, pause work. The API answers `503 temporarily_unavailable` with `Retry-After: 5`. It omits the header if a replay or judge may have been sent, an ingest key was being issued or rotated, or a dataset was being created. A statement timeout before a dataset commit still includes the header. Check whether the operation took effect before repeating it. | Reconnect, check schema and verify a synthetic write and read |
| Migration interrupted | Keep traffic gated, inspect the schema revision and apply the reviewed forward fix or restore. An upgrade that crosses `0004_ingest_fingerprint` can stop partway | Fresh and previous-version upgrade tests agree |
| Suspected duplicate provider spend | Hold dispatch and reconcile intent with provider evidence | Record an auditable resolution before any new charge |
| Restore required | Restore encrypted backup to isolation, keep egress off, shut the runtime role out, quarantine unfinished provider work, reconcile external effects and reapply deletions and revocations from an independent record | Verify counts, scoped reads, permissions, job state and an offline smoke test |

The operator owns backup frequency, protected off-host storage, separate key custody and restore drills. Measure actual recovery time and data loss against agreed objectives. If deletion or revocation history is missing, quarantine restored data and invalidate credentials before access. Expire backup copies on their own schedule. Application rollback alone cannot undo schema changes or external calls.

If a project uses [encryption of captured content](ENCRYPTION.md), keep its operator keys apart from the database backups, keep every key that a retained backup is wrapped under, and check in each restore drill that the restored copy accepts them. A lost operator key cannot be recovered.

The [hardening guide](HARDENING.md) has the proxy, rotation, backup, restore, upgrade and rollback procedures and a verification checklist, each marked as verified against the shipped stack or proposed.

## Maintaining the project

See [repository settings](REPO-SETTINGS.md) for required checks, review rules and maintainer security settings.

- **Each PR** — Review dependency provenance, license, lockfile changes, migrations and resource impact. Keep vendor SDKs optional. Test the lowest advertised SDK compatibility target and maintained versions. Run the service on supported runtimes.
- **Monthly proposal** — Maintainers triage vulnerabilities, outdated actions, provider API drift, pricing provenance and unresolved user reports. Prioritize urgent exposure immediately. Retire integrations lacking a maintainer or reproducible tests through a documented deprecation.
- **Each release** — Publish compatibility notes for SDK, API, schema and providers. Follow semantic versioning for the SDK. Announce breaking changes with migration examples and a supported transition window. Test both a fresh install and upgrade before tagging.
- **Distribution** — Verify package control before advertising installation. A reviewed GitHub Release should trigger an isolated build and protected publication of the inspected wheel and source distribution. Bind [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/) to the intended repository, workflow and environment. Keep OIDC authority restricted to the publishing job. Follow [GitHub secure use guidance](https://docs.github.com/en/actions/reference/security/secure-use). Record artifact digests and a recovery plan for a defective release.
- **Scope control** — Adding another required service needs a measured bottleneck, operating cost, backup implications, named maintenance responsibility and an exit path. Keep the default demo and regression suite usable without paid APIs.
