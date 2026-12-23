# Architecture and decisions

[Project](../README.md) / [Map](STRUCTURE.md) / [Contracts](CONTRACTS.md) / [Risks](THREAT-MODEL.md) / [Scaling](SCALING.md)

**Status** — Proposed for the first self-hosted release. These decisions guide implementation and require evidence before release.

## Boundaries

| Unit | Owns | Must stay independent of |
| --- | --- | --- |
| Python SDK | Scope, timing, capture policy, queue, batching, bounded retry | Dashboard, ORM, server availability |
| FastAPI API | Principal, project policy, validation, transactions and query limits | Browser claims about identity or price |
| Job runner in the server distribution | Lease, execution limits, evaluator versions, reconciliation | Request lifetimes and browser connections |
| PostgreSQL 16+ | Durable trace data, identities, job intent, budgets and results | Provider credentials in captured data |
| Next.js App Router | Session-aware UI, waterfall, React Flow graph, replay comparison | Direct DB access and provider secrets |

The reference host exposes a loopback web entry point. It forwards same-origin API traffic to FastAPI. The SDK uses the loopback API entry point or private container network. Database access stays private. The default installation has three long-running services, with a single coordinated migration step. It should operate offline after installation for local traces and deterministic tests.

## From a call to a trace

```mermaid
sequenceDiagram
    participant App as Agent
    participant S as SDK
    participant E as Exporter
    participant A as API
    participant P as PostgreSQL
    App->>S: Finish a span
    S->>S: Bound and sanitize fields
    alt Queue has capacity
        S-->>E: Enqueue without waiting for space
    else Full or unsafe
        S->>S: Increment loss counter
    end
    S-->>App: Preserve result or original error
    E->>A: Send batch with stable IDs
    A->>P: Validate scope and commit once
    P-->>A: Committed
    A-->>E: Accepted and duplicate counts
```

### D1 · Preserve application behavior

Target Python 3.10+ compatibility with Pydantic, httpx and the standard library. Keep package support separate from the supported runtime used to deploy the server. Test maintained Python versions and disclose compatibility-only runtimes.

Use a context token per nested invocation and reset it in a finally block. Measure duration on a monotonic clock and record UTC wall time for ordering. Async tasks inherit their creation context. [Python documents propagation for asyncio.to_thread](https://docs.python.org/3.10/library/asyncio-task.html#running-in-threads). Provide a fresh [context copy](https://docs.python.org/3/library/contextvars.html#contextvars.copy_context) per explicit thread-pool submission. A raw thread or a new process needs a documented handoff.

Limit traversal before serialization and avoid user-defined string conversion. A single background exporter owns transport and retries. Exporter failure must leave application errors and cancellation intact. Bound flush deadlines and separate forked processes. The trade-off is loss on overflow, process crash or prolonged outage. Consider a durable spool only if measured loss warrants storing extra sensitive data.

### D2 · Keep persistence in PostgreSQL

Use FastAPI with SQLAlchemy 2 async sessions, asyncpg and Alembic. One session per unit of work. A modular server keeps transactional writes and jobs close to their data. PostgreSQL is a shared failure domain. Bound expensive queries and worker connections separately from ingestion.

Persist typed keys and counters for common queries. Use JSONB for variable payloads. Pick targeted GIN indexes for supported containment operators and a separate full-text projection for permitted message text. [PostgreSQL JSONB indexing](https://www.postgresql.org/docs/16/datatype-json.html#JSON-INDEXING) describes the operator trade-offs. Benchmark before indexing large fields. Reconsider partitioning or a separate analytical store only with measured ingest, retention or query pressure.

### D3 · Give long-running operations durable intent

Persist a job and its budget reservation together before acknowledging it. A bounded consumer in the API process may claim work initially. Keep CPU-heavy or time-limited evaluation outside the event loop. FastAPI [background tasks](https://fastapi.tiangolo.com/tutorial/background-tasks/) may wake a consumer after a response. Recovery always scans persisted work.

Use short claims with [SKIP LOCKED](https://www.postgresql.org/docs/16/sql-select.html#SQL-FOR-UPDATE-SHARE), a lease expiry and fencing version. Release database locks before model I/O. Require a current version to commit a result. A crash after possible dispatch creates an uncertain outcome. Pause and reconcile before considering another paid attempt. Move the same runner into a separate process if job demand interferes with request latency.

### D4 · Keep the UI on one origin

Next.js App Router, TypeScript, Tailwind CSS, shadcn/ui and React Flow share one trace selection. Render content as text. Provide a keyboard-accessible list alongside the graph. Paginate large traces and show missing or cyclic relationships without recursive expansion. Disable shared caching of authenticated data. See the [action matrix](THREAT-MODEL.md).

### D5 · Preserve reproducibility

A replay creates a new record tied to one source span. It cannot rewind external systems. Store the permitted input snapshot, model version when available, settings, actor, policy, timestamps, result and cost provenance. Model output can vary between attempts. A regression run fixes the dataset, candidate outputs, evaluator settings and baseline. Default checks run offline. A model judge requires a separate opt-in and budget.

NT-24 keeps case positions and source IDs in an immutable revision and stores
redacted capture snapshots separately. Source deletion or search opt-out
removes the captured values while preserving an explicit unavailable case.
This preserves the evaluation denominator and lets retention remove the
derived content. See [dataset revisions](CONTRACTS.md#dataset-revisions).

### D6 · Interoperate with OpenTelemetry

The [v1 ingestion contract](CONTRACTS.md#ingestion) is the primary SDK wire format. It carries stable IDs, a capture policy version and optional usage. The server derives cost and records price provenance. An optional [OTLP/HTTP](https://opentelemetry.io/docs/specs/otlp/) adapter could map protobuf and JSON payloads into v1 batches.

The adapter follows the same trust rules as native ingestion.

- Pin a [GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/) version per adapter release. Ignore unknown attributes. Record the pinned version only in allowlisted telemetry.
- Authenticate and bound the adapter request before decoding. Pass mapped batches through the shared v1 validation and write path. Apply the v1 size, nesting and field limits, project scope and capture policy. The native endpoint still accepts only its documented JSON representation.
- Derive the project from the ingest key. Derive costs from accepted usage and the server price table. Ignore client-supplied identity and price claims.
- Map trace, span and non-null parent IDs to stable lowercase, hyphenated UUIDs. Preserve parent links and deduplicate by `(project, span_id)`. Document the mapping in the contract before implementation.
- Defer OTLP export to a separate decision.

Keep the adapter optional. It has no required milestone in the [roadmap](ROADMAP.md).

### D7 · Credentials and secrets at rest

| Secret | Storage rule | Verification |
| --- | --- | --- |
| Ingest key | Proposed format `nxt_<public id>_<secret>`, specified in [NT-35](https://github.com/lsaldanach/NoinxTrace/issues/42). Use a random lookup ID and a secret with at least 128 bits from a cryptographic random source. Store the lookup ID and a keyed digest of the secret with a server-side pepper. Compare digests in constant time. Show the full key once at creation. | Database dump and logs contain no usable key. Both an incorrect secret and an unknown ID return `401 unauthenticated`. |
| Dashboard password | Argon2id through a maintained library, with parameters set from the [OWASP guidance](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html). Rehash on login when parameters change. | Parameters are configuration, not code. A test confirms rehash on upgrade. |
| Session token | Random opaque value. Store only a digest server-side. | Revoked and expired sessions fail on the next request. |
| Provider API key | Server environment or secret files only. Never in a database row the API query paths can read. Never in captured data, logs, error text or replay records. | Marker-key test across traces, jobs, audit rows and logs. |
| Captured content | Optional application-level envelope encryption of content columns. Wrap each project's data key with a key held outside the database. Follow the [backup encryption and key custody plan](OPERATIONS.md#lifecycle-and-recovery) in either mode. | Restore encrypted content with the separately held key. Confirm that the restored database alone cannot decrypt those fields. |

A high-entropy random secret does not need a slow password hash. The keyed hash keeps lookup fast on the ingest hot path. The pepper lives in server secret storage, never in the database. It carries a version number so a new pepper can verify alongside the old one. A hash cannot be recomputed without the secret, so a pepper change is complete only when old keys are re-issued or retired.

The implemented form is described in [encryption of captured content](ENCRYPTION.md).

Encrypted fields cannot use the JSONB and full-text indexes from D2. Exclude these fields from plaintext search projections. Document the per-project choice in the operator guide. Store a key ID with each encrypted value. Rewrap data keys when the wrapping key rotates. Use a separate, rate-limited job for full re-encryption.

Allow overlapping ingest keys during rotation so clients can switch without a gap. Audit revocation and enforce it on the next request. Document and test pepper, key-encryption key and provider key rotation before release.

Consider the [GitHub secret scanning partner program](https://docs.github.com/en/code-security/secret-scanning/secret-scanning-partner-program) once the format is stable. A format change after release needs a migration plan.

### D8 · Stateless API replicas

Any ready API replica must be able to serve any request. Store session digests, shared counters and job claims in PostgreSQL. Tier 1 in the [scaling path](SCALING.md) uses that shared state.

- **Rate limits and quotas** for a project or key apply across all replicas. Enforce them with PostgreSQL-backed counters. Use per-process limits to bound local work. Test shared quotas under load with two replicas.
- **Job runner** runs from the same image with a different command. It needs no HTTP port and uses the lease and fencing rules from D3.
- **Pooling** — asyncpg caches prepared statements per connection. Behind PgBouncer in transaction mode this can fail. Set `statement_cache_size=0` in the asyncpg connection, and set the SQLAlchemy dialect option `prepared_statement_cache_size=0` as well. Alternatively use session pooling. Newer PgBouncer releases can track protocol-level prepared statements through [max_prepared_statements](https://www.pgbouncer.org/config.html#max_prepared_statements). Verify the exact version before relying on it. See the [SQLAlchemy asyncpg notes](https://docs.sqlalchemy.org/en/20/dialects/postgresql.html#module-sqlalchemy.dialects.postgresql.asyncpg).
- **Health and readiness** are separate endpoints. Liveness answers from the process alone and never touches the database. Readiness checks the database, the schema revision and migration state, and returns only a minimal status to anonymous callers. A replica that fails readiness leaves the proxy pool but is not restarted for it.
- **Graceful shutdown** stops accepting new batches and drains in-flight requests. SDK retries of unacknowledged batches follow the [v1 retry rules](CONTRACTS.md#atomic-batch-outcomes), including the age and attempt budget.

### D9 · Time partitioning for spans

Status: decided on measured evidence, awaiting human review. Reviewer: no human reviewer yet.

Decision: keep `spans` in one table with the merged btree on `(project_id, started_at, span_id)`. No BRIN index and no partitions for now. No migration follows from this decision.

Evidence: [results](../benchmarks/partitioning/RESULTS.md) of the [experiment](../benchmarks/partitioning/README.md), with 100,000 synthetic spans, 16 days, 8 skewed projects and four balanced repetitions. Times are p50. "One unique" is the merged layout without its duplicate unique index, the fair baseline for the alternatives.

| Measure | Merged | One unique | BRIN | Range partitions |
| --- | --- | --- | --- | --- |
| Read one project hour, ms | 0.97 | 1.03 | 3.02 | 1.24 |
| Read a trace, ms | 0.37 | 0.41 | 0.34 | 0.92 |
| Ingest, spans/s without `ANALYZE` | 15,220 | 17,856 | 18,801 | 13,297 |
| Spans and key tables with indexes, MiB | 72.2 | 66.2 | 56.6 | 85.5 |
| Ingest WAL, MiB | 131.9 | 120.6 | 106.8 | 146.5 |
| Exact duplicate, batch of 100, ms | 5.7 | 5.7 | 6.2 | 3.9 |
| New spans, batch of 100, ms | 12.9 | 11.7 | 11.5 | 13.8 |
| Expire one day, s | 0.41 | 0.41 | 0.48 | 0.50 to 0.52 |
| Retention WAL, bytes per span | 1,201 | 1,204 | 1,216 | 955 to 976 |

Why:

- Partitions improved none of the measured reads. A trace read with no time bound probed all 16 partitions. With a bound it pruned to 2 and was still slower (1.02 ms against 0.39 ms).
- BRIN made both time-range reads about three times slower, with a longer tail, to save about 10 MiB of indexes per 100,000 spans. It wrote 11% less WAL.
- Without `ANALYZE` time, partitioned ingest was 26% slower than the one-unique layout. Counting it, the order reverses (about 8,600 against 7,400 spans/s), because the unpartitioned layouts spent 8.0 s in 69 runs and the partitioned one 4.2 s in 129. That cost is not expected to carry to larger tables: `ANALYZE` samples a bounded number of rows, the 10% threshold makes runs rarer per row as a table grows, and autovacuum runs beside the writers instead of pausing them. This was not measured.
- Partitions were not faster at retention. Markers, keys and derived rows still go in batches, and the per-day times overlap. They wrote about 20% less WAL per span. `DROP` and `DETACH` waited up to 186 ms behind the probe's 200 ms read transaction, and the slowest read and write during retention rose to 170 and 176 ms. The p95 did not change.
- Partitions were faster on duplicates and conflicts (3.8 to 3.9 ms against 5.7 to 6.0 ms) and slower on new spans.

Costs that hold whatever the figures say, if partitioning is reconsidered:

- A unique constraint on a partitioned table must include the partition key. `(project_id, span_id, started_at)` stores a retry with a changed start time as a second span, so an unpartitioned key table must own `(project_id, span_id)` and the fingerprint. The experiment asserts both, and the key table added 16.9 MiB per 100,000 spans.
- Retention is per project and expires whole traces. A partition spans every project and cuts traces at its boundary.
- A read by trace needs a time bound in the application to prune.
- Partitions must exist before data arrives, so creation needs an owner and an alert.

Alternatives set aside without measurement: a default partition (blocks concurrent detach and hides a missing partition), partitions by project (does not help expiry by age) and an external partitioning or analytical service (new dependency without measured need).

Revisit, rerunning the experiment at the new volume first. All thresholds are judgement, not measurements:

- Retained spans pass 10 million, a hundred times the measured volume.
- The `spans` indexes exceed half of the memory of the database host. A linear extrapolation gives about 3 GiB at 10 million spans.
- A retention run takes more than half of the interval between its scheduled starts.
- Ingest or read p95 during retention stays above twice its p95 without it.
- Dead rows in `spans` stay above 20% of live rows for a day despite tuned autovacuum.

A move would be a separate, reviewed migration issue. Its risks: copying a live table and building the key table from it, rewriting foreign keys, the lock needed to swap tables, duplicate IDs accepted if ingestion runs during an incomplete backfill, a rollback path after new writes, and restored backups that predate the change.

Found on the way, for separate issues:

- The `uq_spans_project_id_span_id` index repeated the primary key. Without it the experiment wrote 8.5% less WAL, used 6 MiB less per 100,000 spans and had a higher median ingest rate, with a wide spread in the layout that had it. Revision `0015_drop_span_unique` removed it (NT-50).
- Before the first `ANALYZE` of `spans`, the unpartitioned layouts read about 368 index entries per inserted span. A one-off check of the plan, not part of the committed harness, showed that a connection whose first foreign key check ran on an empty table keeps a plan that filters by project only, until `ANALYZE` or a new connection. The server's pool keeps connections open, so a new installation is probably exposed until autovacuum first analyzes the table. The server was measured later (NT-51); see [planner statistics after installing](OPERATIONS.md#planner-statistics-after-installing).

Limits: one PC running client and server, with light file reads, git and network activity during the measurement; data in memory; 100,000 spans; autovacuum off, with `ANALYZE` and vacuum at fixed points; no traces table, trace aggregates, encrypted values, replicas or long-running growth. Differences smaller than the spread between repetitions are not conclusions.

## Design review

| Scenario | Desired behavior | Evidence needed |
| --- | --- | --- |
| Parent arrives after its children | Child remains visible and later resolves | Reordered and missing-batch integration tests |
| High-volume project shares a database | Other projects retain access within measured limits | Mixed-project saturation report |
| Session revoked while a job waits | No newly authorized dispatch | Queue race test and minimal audit event |
| Provider completes while the worker dies | No blind repeat | Dispatch failure injection and reconciliation drill |
| Operator restores an old backup | Deleted data and obsolete rights stay quarantined | Isolated recovery rehearsal |
| Two API replicas serve one project | Quotas and dedup hold across replicas | Two-replica load test with a shared project quota |
| OTLP payload carries forged identity or price attributes | Ignored. Project and cost come from the server | Fixture with spoofed `gen_ai.*` and vendor attributes |
| Database dump leaks | No usable ingest key or provider key in the dump | Dump inspection with marker keys |
| Span expiry competes with ingestion and reads | Duplicate and conflict decisions unchanged, delay within agreed limits | [Partitioning experiment](#d9--time-partitioning-for-spans) |

Open decisions include the tested deployment profile, supported provider versions, numeric resource limits and recovery objectives. Record material changes with alternatives, risks, reviewer and validation evidence in the relevant issue and this document.
