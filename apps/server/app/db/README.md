# Persistence

[Repository map](../../../../docs/STRUCTURE.md) · [Schema history](migrations/README.md)

Use `create_database_engine()` with `NOINXTRACE_DATABASE_URL` configured as a
`postgresql+asyncpg` URL. Create one session per unit of work with
`create_session_factory(engine)`. The caller manages transactions and disposes
the engine on shutdown.

## Trace storage

Trace and span IDs are scoped to a project. A span's trace foreign key includes
both `project_id` and `trace_id`. Resolve a parent by matching the child's
`(project_id, trace_id, parent_span_id)` to the parent's
`(project_id, trace_id, span_id)`. The parent pointer has no foreign key so a
child can arrive first. A missing or cyclic link leaves the trace graph incomplete.

Span token counts preserve SQL NULL for unknown values. Trace counts and token
totals start at zero. The writer maintains the first start, counts, totals and
`updated_at` in the same transaction as new spans. Runtime grants make span rows
immutable for the application.

## Token prices

Apply `0006_token_costs` and the runtime grants below before starting writers.
The owner appends server-wide `prices` rows with a UUID, exact provider/model,
unique version per pair, uppercase three-letter currency and nonnegative
decimal input and output rates per million tokens. Use up to 12 fractional
digits. The latest `effective_from` at or before the span start supersedes older
versions. Optional `effective_until` is exclusive. A gap leaves cost unknown.

Ingestion records one estimate per new model span in the same transaction.
Keep referenced prices immutable and publish changes as new versions. Existing
spans without a snapshot stay unpriced. Downgrading to `0005_jobs` drops both
pricing tables and all estimates. Restore a backup to recover price history.

## Search text

`0007_search_text` adds `projects.search_text_enabled` (default false) and
`span_search_text`: one row per span field (`input` or `output`) holding the
permitted text, its project, trace and start time, and a stored `tsvector`
generated from `to_tsvector('simple', body)`. A GIN index serves text lookups
and `(project_id, started_at DESC, span_id DESC)` serves scoped pages. The
foreign key to `spans` cascades, so deleting a span deletes its text. Ingestion
writes rows for opted-in projects only and `python -m app.cli set-search
--disable` deletes them. Downgrading to `0006_token_costs` drops the table and
the flag, which also removes every stored search text. See
[Read paths and search](../read/README.md#prompt-and-response-search).

## Datasets

Apply `0008_datasets` before enabling the dataset endpoints. Each revision
belongs to a project-scoped dataset and has a unique version number within
that dataset. The deferred commit check requires every bounded slot and
initial capture snapshot. Primary keys and the slot constraint prevent
appending cases to a published revision. The database-managed transaction ID
and creation timestamp restrict snapshot inserts to publication and keep
tombstones final.
Updates, deletes and truncation remain owner operations.

Only `dataset_capture_content` stores the copied text. Its two source
foreign keys cascade when the input or output projection row is removed.
The case and version remain with their original position, provenance and
source IDs. Disabling search purges both the projection and those snapshots.
See the [lineage contract](../../../../docs/CONTRACTS.md#dataset-revisions).

## Replay

Apply `0009_replay` before enabling replay. The schema owner provisions a
`project_job_budgets` row with currency `USD` and a cumulative ceiling in
cents. Enable `projects.replay_enabled` explicitly after approving the
destination and enabling search for that project. The flag defaults to false.
To order replay policy changes against dispatch commits, take the search
projection's project advisory lock in the owner transaction before updating
the flag. Use `pg_advisory_xact_lock(hashtextextended('search-text:' || project_id, 0))`
with the canonical UUID text as `project_id`.

NT-21 jobs keep the actor, source span, preview digest, reservation and
dispatch marker. Successful results are inserted with settlement in the
same transaction. The result belongs to its original job and input
projection. Deleting the projection cascades to the replay result and retains
the job history. The runtime role cannot update, delete or truncate results.
Keep uncertain reservations held until reconciliation establishes the outcome
and the old sender can no longer dispatch. See [Durable jobs](../jobs/README.md).

## Ingest keys

`ingest_keys` holds one row per key: the public ID, the project, a 32-byte
keyed digest, the pepper version and lifecycle timestamps. It never holds a
secret. See [Ingest keys](../core/README.md#ingest-keys).

## Accounts and sessions

`principals` (Argon2id password hash, optional `disabled_at`), `memberships`
(role per principal and project: viewer, operator or admin), `sessions` (token
digest, never the token) and `auth_throttles` (digest keys, failure counts and
lockout end). See [Dashboard sessions](../core/README.md#dashboard-sessions).

## Runtime grants

Use a dedicated database and a runtime role that owns no objects and inherits
no extra privileges. Provision its login separately. As the database owner,
apply these grants after migrating, substituting the actual database and role
names for `noinxtrace` and `noinxtrace_runtime`.

```sql
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE noinxtrace FROM PUBLIC;
GRANT CONNECT ON DATABASE noinxtrace TO noinxtrace_runtime;
GRANT USAGE ON SCHEMA public TO noinxtrace_runtime;
GRANT SELECT ON public.alembic_version TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE ON public.traces TO noinxtrace_runtime;
GRANT SELECT, INSERT ON public.spans TO noinxtrace_runtime;
GRANT SELECT ON public.prices TO noinxtrace_runtime;
GRANT SELECT, INSERT ON public.usage_estimates TO noinxtrace_runtime;
GRANT SELECT, INSERT ON public.span_search_text TO noinxtrace_runtime;
GRANT SELECT, INSERT ON public.datasets, public.dataset_cases,
    public.dataset_capture_content TO noinxtrace_runtime;
GRANT SELECT ON public.dataset_revisions TO noinxtrace_runtime;
GRANT INSERT (id, project_id, dataset_id, version, case_count)
    ON public.dataset_revisions TO noinxtrace_runtime;
GRANT SELECT, INSERT ON public.replay_results, public.jobs TO noinxtrace_runtime;
GRANT UPDATE (state, lease_version, lease_until, dispatched_at, actual_units, result_id)
    ON public.jobs TO noinxtrace_runtime;
GRANT SELECT, UPDATE (held_units, spent_units)
    ON public.project_job_budgets TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE ON public.ingest_keys TO noinxtrace_runtime;
GRANT SELECT ON public.projects, public.principals, public.memberships TO noinxtrace_runtime;
GRANT UPDATE (password_hash) ON public.principals TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.sessions TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.auth_throttles TO noinxtrace_runtime;
```

The migration owner manages the schema and project records. The runtime role
has no DDL, span or search text update or delete privileges and cannot switch search on or off and cannot delete ingest keys; a
key ends by revocation or expiry. It cannot create, rename or delete accounts or
memberships and can change only a password hash, so a compromised server process
cannot grant itself a role; the host-side bootstrap command does that as the
owner. Retention will use a separate
role. The runtime grants cover tables across all projects. The application
must authorize the project and scope every query to it.

Compose sets database-level privileges at initialization. Its migration service
applies the schema and table grants after `upgrade head`. The readiness probe
uses the `alembic_version` grant to check the current revision.
