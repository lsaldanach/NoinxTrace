# Architecture and decisions

[Project](../README.md) / [Map](STRUCTURE.md) / [Contracts](CONTRACTS.md) / [Risks](THREAT-MODEL.md)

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

## Design review

| Scenario | Desired behavior | Evidence needed |
| --- | --- | --- |
| Parent arrives after its children | Child remains visible and later resolves | Reordered and missing-batch integration tests |
| High-volume project shares a database | Other projects retain access within measured limits | Mixed-project saturation report |
| Session revoked while a job waits | No newly authorized dispatch | Queue race test and minimal audit event |
| Provider completes while the worker dies | No blind repeat | Dispatch failure injection and reconciliation drill |
| Operator restores an old backup | Deleted data and obsolete rights stay quarantined | Isolated recovery rehearsal |

Open decisions include the tested deployment profile, supported provider versions, numeric resource limits and recovery objectives. Record material changes with alternatives, risks, reviewer and validation evidence in the relevant issue and this document.
