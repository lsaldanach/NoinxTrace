# Scaling path

[Design](ARCHITECTURE.md) · [Operations](OPERATIONS.md) · [Security](THREAT-MODEL.md) · [Roadmap](ROADMAP.md)

**Status** — Proposed. Set thresholds from the [capacity experiment](OPERATIONS.md#capacity-experiment). No tier is measured yet; the [capacity report](CAPACITY.md) covers one API process on one laptop.

## Principle

Scale only on measured pressure. Keep PostgreSQL the only required stateful service. Review the failure modes and tests for each change. Use the scope control rule in [Operations](OPERATIONS.md) before adding a required service.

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
| 0 | Single host with Docker Compose. Proposed default. | Starting point | None |
| 1 | Several API replicas behind a reverse proxy. Runner in its own process. | Sustained API CPU use or event-loop lag. Job work raises API latency. | Use a shared proxy entry point. Run the worker from the same image with a separate command. See [D8](ARCHITECTURE.md#d8--stateless-api-replicas). |
| 2 | Tuned PostgreSQL | Pool wait, autovacuum lag, slow time-range reads, long expiry deletes | Connection pooler, autovacuum settings, BRIN on time columns, time partitions. |
| 3 | Read replica for dashboard queries | Dashboard reads slow ingest on the primary after tuning | Route read-only dashboard queries to a standby. |
| 4 | Optional analytical store | Aggregations stay slow after Tiers 2 and 3 with query plans reviewed | Pluggable read model behind a repository interface. Never required. |

## Tier details

### Tier 0 · Single host

Target three services on one host. Run PostgreSQL, the API and the web app. The runner can initially share the API process. Local traces and deterministic tests should work offline.

| Item | Detail |
| --- | --- |
| New failure mode | Host loss. Mitigation is backup and restore, not replication. |
| Invariants | Project isolation and idempotent ingest. Hold the reservation and reconcile an uncertain dispatch before any further paid attempt. |

### Tier 1 · API replicas and a separate runner

Replicas are stateless. Session digests, shared quotas and job claims live in PostgreSQL. The runner uses [leases and fencing](ARCHITECTURE.md#d3--give-long-running-operations-durable-intent). A lost lease after possible dispatch requires reconciliation before another paid attempt.

| Item | Detail |
| --- | --- |
| New failure mode | Per-replica limits drift. Rolling upgrades mix schema and code versions. A proxy keeps routing to an unready replica. |
| Invariants | Project and key quotas apply across replicas. Compatible replicas accept the same v1 batch. Readiness gates traffic. Only the current lease holder can commit a job result. |
| Test | Exercise shared quotas and retry a batch across two replicas. Expire a lease after possible dispatch and confirm that recovery pauses for reconciliation. |

### Tier 2 · Tuned PostgreSQL

Do these in order and stop when the pressure is gone.

1. **Connection pooler.** Budget connections as described in [Operations](OPERATIONS.md#set-limits-before-testing). Follow the [pooling guidance in D8](ARCHITECTURE.md#d8--stateless-api-replicas) and test the selected mode.
2. **Autovacuum.** Spans are append-only, but inserts still need vacuum for freezing and visibility maps. PostgreSQL 16 triggers autovacuum on inserts as well as dead rows. Tune per-table settings for the spans table and watch dead tuples on job and session tables, which are updated often.
3. **BRIN on time columns.** A [BRIN index](https://www.postgresql.org/docs/16/brin.html) is small and fits columns that correlate with physical order, such as `started_at` or ingest time on an append-only table. Late-arriving spans weaken that correlation, so compare query plans before and after.
4. **Time-range partitioning.** [Declarative partitioning](https://www.postgresql.org/docs/16/ddl-partitioning.html) of spans by time lets retention run as `DETACH PARTITION` then `DROP`, instead of long deletes.

A unique constraint on a partitioned table must include its partition key. The [v1 deduplication key](CONTRACTS.md#atomic-batch-outcomes) remains `(project, span_id)` across time partitions. A separate dedup table with that key is one option. Write its marker and span in the same transaction. A timestamp change must still trigger a conflict when it moves the span to another partition.

Record the design in a decision issue before a migration. Preserve comparison of the full validated submitted span. Keep dedup markers longer than the accepted retry window, as required by the [lifecycle plan](OPERATIONS.md#lifecycle-and-recovery). A retry must never restore expired or deleted content.

| Item | Detail |
| --- | --- |
| New failure mode | Partition creation is missed and inserts fail or land in a default partition. A dropped partition removes data still referenced by a dataset or replay. |
| Invariants | Dedup survives partition changes. Dropping a partition applies the retention and deletion rules for derived records. Project filters stay in every query and index. |
| Test | Retry a span after its partition was detached. Reuse the same ID with a changed timestamp across a partition boundary and expect a conflict. Rehearse an Alembic upgrade on a populated database. |

### Tier 3 · Read replica for dashboard queries

A hot standby serves read-only queries. See [hot standby](https://www.postgresql.org/docs/16/hot-standby.html).

| Item | Detail |
| --- | --- |
| New failure mode | Replication lag. A user sends a batch and does not see it. A revoked key or session still appears valid on a lagging read. |
| Invariants | Use the primary for authorization, jobs, quotas and ingestion. Check current access on the primary even for standby reads. Use the primary for any read where standby lag could expose expired or purged data. |
| Read-your-writes | After an ingest or a replay request the UI reads from the primary, or waits for a known position, or shows a lag notice. Pick one and test it. |
| Test | Delay replication with a controlled fixture. Confirm that revocation, expiry, deletion and job state take effect. Verify the selected read-your-writes behavior. |

### Tier 4 · Optional analytical store

Use it only if Tiers 2 and 3 cannot meet a measured aggregation need. It is not required and not on the roadmap.

- Sit behind a repository interface, with PostgreSQL as the reference implementation and the one tested in CI.
- Receive data as a derived copy. PostgreSQL stays the source of truth for identity, grants, jobs, budgets and deletion.
- Apply the same project scope, retention and deletion propagation. A purge must reach the copy.
- A second store adds backup, upgrade and credential work. Follow the scope control rule in [Operations](OPERATIONS.md): measured bottleneck, cost, named maintainer and exit path.

## Write path efficiency

| Practice | Why | Check |
| --- | --- | --- |
| Use multi-row `INSERT ... ON CONFLICT DO NOTHING` inside one batch transaction | Fewer round trips. See [INSERT](https://www.postgresql.org/docs/16/sql-insert.html). | Measure statement count at the v1 batch limit. |
| Check skipped IDs before commit | Compare against the original validated span using the v1 equality rules. Stored content may have been filtered or expired. Any mismatch rolls back the batch with `409 span_conflict`. | Atomic conflict fixture leaves no partial writes. |
| Resolve duplicates inside one batch before insert | Compare entries that share the project-scoped span ID. | Acknowledge one new span and one duplicate for two identical copies of a new span. Reject changed entries with no partial writes. |
| Split SQL inserts when required by driver limits | Keep all chunks in the same transaction. Apply the [v1 wire limits](CONTRACTS.md#representation-and-validation) before writing. | A valid batch at the v1 size limit commits. A conflict in a later chunk rolls it all back. |
| Keep large JSONB out of hot index columns | Typed columns carry filters and counters. Index only the fields that queries need. | Query plans use typed columns for list views. |
| Plan for TOAST | Large values are compressed or stored [out of line](https://www.postgresql.org/docs/16/storage-toast.html). Reading a payload costs extra I/O. List views should not select payload columns. | List queries do not detoast payloads. |
| Avoid updating wide rows | An update rewrites the row version. Keep spans append-only and put mutable state in small tables. | Job updates do not touch span rows. |

## Multi-tenant fairness

All projects share one database. One busy project must not starve the others.

- **Per-project quotas.** Budget spans per minute, stored bytes, replay jobs and judge spend. Enforce shared quotas in PostgreSQL. Apply the v1 bytes-per-batch limit separately.
- **Per-key quotas.** Limit traffic from a leaked or misbehaving key. See the [threat model](THREAT-MODEL.md).
- **Global concurrency caps** for ingest, expensive queries and runner slots, with a fair share per project.
- **Bounded read cost**: narrow time windows, capped search terms, page limits and statement timeouts.
- **Noisy-neighbor test**: run a noisy project and a quiet project together, as in the [capacity experiment](OPERATIONS.md#capacity-experiment). Pass only if the quiet project keeps its latency and acceptance within the agreed envelope and the noisy one is shed with a safe reason and backoff hint.

## Rules for every tier

- Add a tier only through a decision issue with the trigger metric, the measured result and a rollback.
- Document the tested configuration with every performance claim.
- Re-run isolation, idempotency and no-duplicate-spend tests after each change.
- Keep the default install simple. Higher tiers are optional and documented.
