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

### D6 · Interoperate with OpenTelemetry instead of competing

The native v1 contract stays the primary SDK wire format. It carries the capture policy, deduplication identity and cost provenance that the SDK controls. Plan an optional [OTLP/HTTP](https://opentelemetry.io/docs/specs/otlp/) ingest adapter that accepts protobuf and JSON payloads and maps them into v1 spans. This lets operators reuse existing instrumentations and avoids lock-in to one SDK.

The adapter is a translation layer, not a second trust path. It must follow these rules:

- Map the [GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/) (`gen_ai.*` attributes) defensively. They are still marked Development, so names and shapes can change. Pin one convention version per adapter release, ignore unknown attributes and record the pinned version in the mapped span.
- Apply the same validation, size and nesting limits, project scope and capture policy as `POST /v1/ingest`. Run the mapped span through the same code path, not a copy of it.
- Never trust identity or price fields from attributes. The project comes from the ingest key. Cost comes from the server price table with its provenance, not from a `gen_ai.*` or vendor attribute.
- Derive stable v1 span IDs from OTLP trace and span IDs so retries deduplicate. Document the mapping in the contract before building it.
- Defer the export path. Emitting OTLP from NoinxTrace needs its own decision once there is demand.

The trade-off is a second input format to test and keep current. Keep it optional and behind its own flag. A release may ship without it.

### D7 · Credentials and secrets at rest

| Secret | Storage rule | Verification |
| --- | --- | --- |
| Ingest key | Format `nxt_<public id>_<secret>`. The public id is a short random lookup value. The secret has at least 128 bits from a cryptographic random source. Store only a keyed hash, HMAC-SHA-256 with a server-side pepper, or another strong one-way digest. Compare in constant time. Show the full key once at creation. | Database dump and logs contain no usable key. A wrong secret with a valid public id fails in the same path as an unknown id. |
| Dashboard password | Argon2id through a maintained library, with parameters set from the [OWASP guidance](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html). Rehash on login when parameters change. | Parameters are configuration, not code. A test confirms rehash on upgrade. |
| Session token | Random opaque value. Store only a digest server-side. | Revoked and expired sessions fail on the next request. |
| Provider API key | Server environment or secret files only. Never in a database row the API query paths can read. Never in captured data, logs, error text or replay records. | Marker-key test across traces, jobs, audit rows and logs. |
| Captured content | Optional application-level envelope encryption of content columns. A data key per project is wrapped by a key-encryption key held outside the database, from an operator-supplied key file or a KMS. Disk encryption is recommended in all cases. | Restore test with and without the key. Backups alone reveal no content. |

A high-entropy random secret does not need a slow password hash. The keyed hash keeps lookup fast on the ingest hot path. The pepper lives in server secret storage, never in the database. It carries a version number so a new pepper can verify alongside the old one. A hash cannot be recomputed without the secret, so a pepper change is complete only when old keys are re-issued or retired.

Envelope encryption has a real cost. Encrypted fields cannot use the JSONB and full-text indexes from D2. A search projection of the same text puts plaintext back in the database. Make it a per-project choice. State it plainly in the operator guide: searchable content or encrypted content, not both for the same field. Store a key id with each encrypted value. Rotation re-wraps data keys without rewriting content, and a full re-encryption is a separate, rate-limited job.

Rotation story: a project may hold two active ingest keys so a client can switch without a gap. Revocation takes effect on the next request and is audited. Pepper, key-encryption key and provider key rotation each have a documented, tested procedure before release.

A later option is to register the `nxt_` prefix with the [GitHub secret scanning partner program](https://docs.github.com/en/code-security/secret-scanning/secret-scanning-partner-program). That needs a stable, unique format first, so do not change the key format after release without a migration plan.

### D8 · Stateless API replicas

Any API replica must be able to serve any request. Keep request state in PostgreSQL, or in signed or opaque server-side session rows. Do not keep sessions, counters or job claims in process memory. This makes Tier 1 in the [scaling path](SCALING.md) a configuration change.

- **Rate limits and quotas** must stay correct with N replicas. Use PostgreSQL-backed counters for project and key quotas. A per-replica limit is acceptable only when documented as divided across replicas, and then the effective ceiling is N times the setting. Test the limit with two replicas under load.
- **Job runner** runs from the same image with a different command. It needs no HTTP port and uses the lease and fencing rules from D3.
- **Pooling** — asyncpg caches prepared statements per connection. Behind PgBouncer in transaction mode this can fail. Set `statement_cache_size=0` in the asyncpg connection, and set the SQLAlchemy dialect option `prepared_statement_cache_size=0` as well. Alternatively use session pooling. Newer PgBouncer releases can track protocol-level prepared statements through [max_prepared_statements](https://www.pgbouncer.org/config.html#max_prepared_statements). Verify the exact version before relying on it. See the [SQLAlchemy asyncpg notes](https://docs.sqlalchemy.org/en/20/dialects/postgresql.html#module-sqlalchemy.dialects.postgresql.asyncpg).
- **Health and readiness** are separate endpoints. Liveness answers from the process alone and never touches the database. Readiness checks the database, the schema revision and migration state, and returns only a minimal status to anonymous callers. A replica that fails readiness leaves the proxy pool but is not restarted for it.
- **Graceful shutdown** drains in-flight requests and stops accepting new batches. Unacknowledged SDK batches retry safely because ingest is idempotent.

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

Open decisions include the tested deployment profile, supported provider versions, numeric resource limits and recovery objectives. Record material changes with alternatives, risks, reviewer and validation evidence in the relevant issue and this document.
