# Scaling path

[Design](ARCHITECTURE.md) · [Operations](OPERATIONS.md) · [Security](THREAT-MODEL.md) · [Roadmap](ROADMAP.md)

**Status** — Proposed. No tier is measured yet. Triggers below are metrics to watch, not numbers to trust. Set thresholds from the [capacity experiment](OPERATIONS.md#capacity-experiment).

## Principle

Scale only on measured pressure. Keep PostgreSQL the only required stateful service. Each tier adds one change, one new failure mode and a test. Do not skip a tier without a measurement that shows why. Adding a required service follows the scope control rule in [Operations](OPERATIONS.md).

```mermaid
flowchart LR
    T0["Tier 0<br/>One host, compose"] --> T1["Tier 1<br/>API replicas + runner"]
    T1 --> T2["Tier 2<br/>Tuned PostgreSQL"]
    T2 --> T3["Tier 3<br/>Read replica"]
    T3 -.->|only if justified| T4["Tier 4<br/>Optional analytics store"]
```

## Tiers

| Tier | Shape | Trigger metric | Change |
| --- | --- | --- | --- |
| 0 | Single host, `docker compose up`. Default. | Starting point | None |
| 1 | Several API replicas behind a reverse proxy. Runner in its own process. | API CPU or event-loop lag sustained. Job lag raises API latency. | Run the same image with another command. Move the proxy to a shared entry point. See [D8](ARCHITECTURE.md). |
| 2 | Tuned PostgreSQL | Pool wait, autovacuum lag, slow time-range reads, long expiry deletes | Connection pooler, autovacuum settings, BRIN on time columns, time partitions. |
| 3 | Read replica for dashboard queries | Dashboard reads slow ingest on the primary after tuning | Route read-only dashboard queries to a standby. |
| 4 | Optional analytical store | Aggregations stay slow after Tiers 2 and 3 with query plans reviewed | Pluggable read model behind a repository interface. Never required. |

## Tier details

### Tier 0 · Single host

One Postgres, API, runner and web service. This is the supported default and the reference for every claim. Offline operation for local traces and deterministic tests stays intact.

| Item | Detail |
| --- | --- |
| New failure mode | Host loss. Mitigation is backup and restore, not replication. |
| Invariants | Project isolation, idempotent ingest, no duplicate spend. |

### Tier 1 · API replicas and a separate runner

Replicas are stateless. Sessions, quotas and job claims live in PostgreSQL. The runner uses leases and fencing from D3, so two runners cannot dispatch the same paid call.

| Item | Detail |
| --- | --- |
| New failure mode | Per-replica limits drift. Rolling upgrades mix schema and code versions. A proxy keeps routing to an unready replica. |
| Invariants | The same project quota applies on any replica. An old and a new replica both accept the same v1 batch. Readiness gates traffic. Two runners never claim one job. |
| Test | Two-replica load test with one shared quota and a retried batch sent to both replicas. |

### Tier 2 · Tuned PostgreSQL

Do these in order and stop when the pressure is gone.

1. **Connection pooler.** Sum pool sizes per [Operations](OPERATIONS.md). In transaction mode disable the asyncpg statement cache (D8).
2. **Autovacuum.** Spans are append-only, but inserts still need vacuum for freezing and visibility maps. PostgreSQL 16 triggers autovacuum on inserts as well as dead rows. Tune per-table settings for the spans table and watch dead tuples on job and session tables, which are updated often.
3. **BRIN on time columns.** A [BRIN index](https://www.postgresql.org/docs/16/brin.html) is small and fits columns that correlate with physical order, such as `started_at` or ingest time on an append-only table. Late-arriving spans weaken that correlation, so compare query plans before and after.
4. **Time-range partitioning.** [Declarative partitioning](https://www.postgresql.org/docs/16/ddl-partitioning.html) of spans by time lets retention run as `DETACH PARTITION` then `DROP`, instead of long deletes.

Partitioning affects the dedup constraint. A primary or unique key on a partitioned table must include every partition key column. The `(project_id, span_id)` constraint from the [contract](CONTRACTS.md) cannot stay as it is. Options:

| Option | Benefit | Cost |
| --- | --- | --- |
| Separate small dedup table keyed on `(project_id, span_id)` | Keeps global dedup. Small and easy to retain longer than spans. | Extra write per span. Needs one transaction with the span insert. |
| Include a `started_at` bucket in the key | One table. | A retry with a different bucket is not caught. Needs the bucket to be derived from stable fields. |

This needs a decision issue before any migration. The decision must state how idempotent ingest and the conflict comparison survive, and how dedup markers outlive span retention as required in [Operations](OPERATIONS.md).

| Item | Detail |
| --- | --- |
| New failure mode | Partition creation is missed and inserts fail or land in a default partition. A dropped partition removes data still referenced by a dataset or replay. |
| Invariants | Dedup survives partition changes. Dropping a partition applies the retention and deletion rules for derived records. Project filters stay in every query and index. |
| Test | Retry a span after its partition was detached. Insert across a partition boundary. Rehearse an Alembic upgrade on a populated database. |

### Tier 3 · Read replica for dashboard queries

A hot standby serves read-only queries. See [hot standby](https://www.postgresql.org/docs/16/hot-standby.html).

| Item | Detail |
| --- | --- |
| New failure mode | Replication lag. A user sends a batch and does not see it. A revoked key or session still appears valid on a lagging read. |
| Invariants | Never route job claims, auth reads and writes, quota counters or ingest to a replica. Row locking such as `FOR UPDATE` is not available on a standby. Authorization checks for reads run against the primary, or the lag is bounded and documented. A revoked grant is never honored from a replica. |
| Read-your-writes | After an ingest or a replay request the UI reads from the primary, or waits for a known position, or shows a lag notice. Pick one and test it. |
| Test | Delay replication with a controlled fixture. Confirm that revocation and job state are correct and that reads show a lag notice. |

### Tier 4 · Optional analytical store

Use it only if Tiers 2 and 3 cannot meet a measured aggregation need. It is not required and not on the roadmap.

- Sit behind a repository interface, with PostgreSQL as the reference implementation and the one tested in CI.
- Receive data as a derived copy. PostgreSQL stays the source of truth for identity, grants, jobs, budgets and deletion.
- Apply the same project scope, retention and deletion propagation. A purge must reach the copy.
- A second store adds backup, upgrade and credential work. Follow the scope control rule in [Operations](OPERATIONS.md): measured bottleneck, cost, named maintainer and exit path.

## Write path efficiency

| Practice | Why | Check |
| --- | --- | --- |
| One multi-row `INSERT ... ON CONFLICT DO NOTHING` per batch, in one transaction | Fewer round trips. See [INSERT](https://www.postgresql.org/docs/16/sql-insert.html). | Batch of N spans takes a constant number of statements. |
| Compare conflicting rows after insert | `DO NOTHING` alone cannot tell an identical retry from a changed span. Select the existing rows for skipped IDs and compare content. A mismatch aborts the batch with a conflict, as the contract requires. | Atomic conflict fixture leaves no partial writes. |
| Resolve duplicates inside one batch before insert | Detect two entries with one ID in application code. | Same ID twice in one batch is accepted or rejected as the contract states. |
| Chunk large batches | The PostgreSQL protocol limits a statement to 32,767 bind parameters in asyncpg. | A batch at the size limit succeeds. |
| Keep large JSONB out of hot index columns | Typed columns carry filters and counters. Index only the fields that queries need. | Query plans use typed columns for list views. |
| Plan for TOAST | Large values are compressed or stored [out of line](https://www.postgresql.org/docs/16/storage-toast.html). Reading a payload costs extra I/O. List views should not select payload columns. | List queries do not detoast payloads. |
| Avoid updating wide rows | An update rewrites the row version. Keep spans append-only and put mutable state in small tables. | Job updates do not touch span rows. |

## Multi-tenant fairness

All projects share one database. One busy project must not starve the others.

- **Per-project quotas** for spans per minute, bytes per batch, stored bytes, replay jobs and judge spend. Enforce them in PostgreSQL so they hold across replicas.
- **Per-key quotas** so one leaked or misbehaving key is contained and purgeable. See [Threat model](THREAT-MODEL.md).
- **Global concurrency caps** for ingest, expensive queries and runner slots, with a fair share per project.
- **Bounded read cost**: narrow time windows, capped search terms, page limits and statement timeouts.
- **Noisy-neighbor test**: run a noisy project and a quiet project together, as in the [capacity experiment](OPERATIONS.md#capacity-experiment). Pass only if the quiet project keeps its latency and acceptance within the agreed envelope and the noisy one is shed with a safe reason and backoff hint.

## Rules for every tier

- Add a tier only through a decision issue with the trigger metric, the measured result and a rollback.
- Document the tested configuration with every performance claim.
- Re-run isolation, idempotency and no-duplicate-spend tests after each change.
- Keep the default install simple. Higher tiers are optional and documented.
