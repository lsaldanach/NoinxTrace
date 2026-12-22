# Operations and sustainability

[Roadmap](ROADMAP.md) · [Design](ARCHITECTURE.md) · [Security](THREAT-MODEL.md)

The initial target is a single operator-managed host with PostgreSQL as the only stateful service. Throughput, operating cost, availability, recovery time and SDK overhead remain unmeasured.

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

| Observed pressure | First response | When to revisit architecture |
| --- | --- | --- |
| Slow filtered reads | Inspect representative query plans, bound ranges and compare targeted indexes | Sustained contention after tuning warrants a read model review |
| Job lag harms API latency | Cap concurrency, split budgets and isolate CPU-heavy work | Separate the runner process if interference persists |
| Expiry creates long locks | Short batched deletes, index review and vacuum monitoring | Consider time partitions after testing pruning and uniqueness |
| Provider outage | Pause new dispatch, surface unknown results and protect reservations | Evaluate alternatives only with matching authorization and cost limits |

## Lifecycle and recovery

The operator sets finite retention before accepting traffic. Document separate windows for spans and search text, dataset revisions, replay inputs, results, audit metadata, deduplication markers and backups. Keep markers longer than accepted retry windows. Limit accepted event age. Purge on schedule and on authorized requests. Track progress and propagate deletion to derived records. Exclude expired data immediately from reads while cleanup completes.

| Failure | Operator action | Evidence before resuming |
| --- | --- | --- |
| Postgres unavailable | Mark readiness false, return bounded transient failures, pause work | Reconnect, check schema and verify a synthetic write and read |
| Migration interrupted | Keep traffic gated, inspect the schema revision and apply the reviewed forward fix or restore | Fresh and previous-version upgrade tests agree |
| Suspected duplicate provider spend | Hold dispatch and reconcile intent with provider evidence | Record an auditable resolution before any new charge |
| Restore required | Restore encrypted backup to isolation, keep egress off, reconcile external effects and reapply deletions and revocations from an independent record | Verify counts, scoped reads, permissions, job state and an offline smoke test |

The operator owns backup frequency, protected off-host storage, separate key custody and restore drills. Measure actual recovery time and data loss against agreed objectives. If deletion or revocation history is missing, quarantine restored data and invalidate credentials before access. Expire backup copies on their own schedule. Application rollback alone cannot undo schema changes or external calls.

The [hardening guide](HARDENING.md) has the proxy, rotation, backup, restore, upgrade and rollback procedures and a verification checklist, each marked as verified against the shipped stack or proposed.

## Maintaining the project

See [repository settings](REPO-SETTINGS.md) for required checks, review rules and maintainer security settings.

- **Each PR** — Review dependency provenance, license, lockfile changes, migrations and resource impact. Keep vendor SDKs optional. Test the lowest advertised SDK compatibility target and maintained versions. Run the service on supported runtimes.
- **Monthly proposal** — Maintainers triage vulnerabilities, outdated actions, provider API drift, pricing provenance and unresolved user reports. Prioritize urgent exposure immediately. Retire integrations lacking a maintainer or reproducible tests through a documented deprecation.
- **Each release** — Publish compatibility notes for SDK, API, schema and providers. Follow semantic versioning for the SDK. Announce breaking changes with migration examples and a supported transition window. Test both a fresh install and upgrade before tagging.
- **Distribution** — Verify package control before advertising installation. A reviewed GitHub Release should trigger an isolated build and protected publication of the inspected wheel and source distribution. Bind [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/) to the intended repository, workflow and environment. Keep OIDC authority restricted to the publishing job. Follow [GitHub secure use guidance](https://docs.github.com/en/actions/reference/security/secure-use). Record artifact digests and a recovery plan for a defective release.
- **Scope control** — Adding another required service needs a measured bottleneck, operating cost, backup implications, named maintenance responsibility and an exit path. Keep the default demo and regression suite usable without paid APIs.
