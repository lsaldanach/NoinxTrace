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

## Regression runs

Apply `0010_eval_runs` before enabling `/v1/eval-runs`. The tables are
append-only for the runtime role:

- `eval_runs` freezes one run: the dataset revision and its case count (the
  denominator), the actor, a label, the evaluator engine version, the
  evaluator settings and their digest, the candidate digest, the thresholds and
  an optional baseline. A foreign key on the baseline row also requires the
  same revision and evaluator digest, so a baseline can never be measured
  differently. No column changes after insert.
- `eval_run_outputs` holds candidate outputs while the job is queued or leased.
  Only the run publishing transaction can insert them. The job settlement
  trigger deletes them on success, failure or cancellation. Outputs for captured
  cases are tied to live snapshots by a foreign key with `ON DELETE CASCADE`.
  Search opt-out purges the snapshots and their candidate copies in the same
  transaction. Unavailable snapshots receive no output row.
- `eval_results` holds one row per case and evaluator: kind, version, status
  (`pass`, `fail`, `error` or `skipped`) and a content-free code. Skipped
  rows keep tombstoned and missing cases in the denominator.
- `eval_summaries` holds the verdict, counts and reasons. A deferred trigger
  commits it only with exactly one result per case and evaluator. Inserts into
  results and summaries lock the same run row. Result inserts enforce the run's
  case and evaluator bounds and reject additions after the verdict.

A run's job uses operation `evaluation`, the run ID as `grant_id`, the revision
as `source_id` and a zero ceiling. Provision a `project_job_budgets` row for
the project (a zero limit is enough) before submitting runs; without it the
API answers 409. Runs make no provider call and spend nothing.

The runtime role needs `SELECT, INSERT` on `eval_results` and `eval_summaries`,
and `SELECT` plus column-level `INSERT` on `eval_runs` and `eval_run_outputs`.
PostgreSQL assigns the publication fields and capture link. Owner-run triggers
handle row locks and output cleanup. See the grants below.
Downgrading to `0009_replay` drops all runs, candidate outputs and results.
Their jobs remain, and the downgrade removes the `ix_jobs_evaluation_run`
index. Export results first.
For a local database already stamped with a development version of
`0010_eval_runs`, rebuild the database or run the downgrade and upgrade after
exporting results. Alembic applies the updated revision when upgrading from
`0009_replay`.

## Ingest quota buckets

Apply `0011_ingest_quota` before starting this version of the API.
`ingest_quota_buckets` holds one row per project and one per ingest key, with
the remaining allowance and its refill time. The runtime role needs
`SELECT, INSERT` and column-level `UPDATE (units, refilled_at)`. Downgrading
drops the buckets, which refills every quota, and the `ix_jobs_unfinished`
index.

## Model judge

Apply `0013_judge` before starting this version of the API. It adds
`projects.judge_model` (default `NULL`, which keeps judging off), allows the job
operation `judge` and creates `eval_judgements`: one row per successful verdict
with the job and run, case position, rubric and judge versions, provider, model,
price, token counts, verdict, score and uncertainty. It holds no content. The
runtime role needs `SELECT` and column-level `INSERT`; PostgreSQL assigns
`created_at`.

The schema owner enables one project by setting `judge_model` to a model that
the host lists for replay. To order that change against dispatch commits, take
the same project advisory lock described under [Replay](#replay) first. See the
[model judge](../evaluation/README.md#model-judge).

A judge job uses the run ID as `source_id` and a UUID derived from the run and
case position as `grant_id`. [Retention](../../../../docs/OPERATIONS.md#retention-and-deletion) deletes a run's
`eval_judgements` rows and settled judge jobs before the run. Dispatched and
uncertain judge jobs stay. The partial index `ix_jobs_judge_source` serves both
the lookup by run and that cleanup.

Downgrading to `0012_retention` drops the verdicts and the column. It fails
and changes nothing while any `judge` job exists, so spend history is never
discarded to downgrade.

## Capture encryption

Apply `0014_encryption` before starting this version of the API. It adds
`project_keys` (wrapped data and fingerprint keys with a use counter),
`projects.encryption_state` and `encryption_key_id`, the sealed capture columns
and their key IDs on `spans`, and `spans.fingerprint_keyed`. Every project
starts unencrypted and nothing is rewritten. The runtime role needs `SELECT` and
column-level `UPDATE (uses)` on `project_keys`; only the schema owner creates,
rewraps or deletes keys. A trigger refuses any decrease of `uses`, and
execution of its function is revoked from `PUBLIC`. The downgrade is refused while any project key exists,
because sealed values would be lost. See
[encryption](../../../../docs/ENCRYPTION.md).

## Span key

`(project_id, span_id)` is the primary key of `spans`, the target of the foreign
keys to it and the arbiter for duplicate ingestion. `0015_drop_span_unique`
removes a second unique index on the same columns. See
[locks and operator steps](migrations/README.md#dropping-the-duplicate-span-key-0015_drop_span_unique).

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
GRANT SELECT, UPDATE (uses) ON public.project_keys TO noinxtrace_runtime;
GRANT SELECT, UPDATE (held_units, spent_units)
    ON public.project_job_budgets TO noinxtrace_runtime;
GRANT SELECT, INSERT ON public.eval_results,
    public.eval_summaries TO noinxtrace_runtime;
GRANT SELECT ON public.eval_run_outputs TO noinxtrace_runtime;
GRANT INSERT (project_id, run_id, position, output)
    ON public.eval_run_outputs TO noinxtrace_runtime;
GRANT SELECT ON public.eval_runs TO noinxtrace_runtime;
GRANT INSERT (project_id, id, revision_id, case_count, actor_id, label,
    engine_version, evaluators, evaluator_digest, candidate_digest,
    min_pass_bp, max_regressions, baseline_run_id)
    ON public.eval_runs TO noinxtrace_runtime;
GRANT SELECT ON public.eval_judgements TO noinxtrace_runtime;
GRANT INSERT (project_id, job_id, run_id, position, rubric_version,
    judge_version, provider, model, price_id, input_tokens, output_tokens,
    verdict, score, uncertainty)
    ON public.eval_judgements TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE ON public.ingest_keys TO noinxtrace_runtime;
GRANT SELECT ON public.projects, public.principals, public.memberships TO noinxtrace_runtime;
GRANT SELECT (project_id, trace_id, completed_at) ON public.trace_deletions TO noinxtrace_runtime;
GRANT SELECT (project_id, span_id) ON public.deleted_spans TO noinxtrace_runtime;
GRANT EXECUTE ON FUNCTION public.request_trace_deletion(uuid, uuid, uuid) TO noinxtrace_runtime;
GRANT UPDATE (password_hash) ON public.principals TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.sessions TO noinxtrace_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.auth_throttles TO noinxtrace_runtime;
```

The migration owner manages the schema and project records. The runtime role
has no DDL, span or search text update or delete privileges and cannot switch search on or off and cannot delete ingest keys; a
key ends by revocation or expiry. It cannot create, rename or delete accounts or
memberships and can change only a password hash, so a compromised server process
cannot grant itself a role; the host-side bootstrap command does that as the
owner. [Retention](../../../../docs/OPERATIONS.md#retention-and-deletion)
runs as the owner. For deletion the runtime role can only read marker IDs and
call `request_trace_deletion`, which marks one trace per call when the actor ID it
is given belongs to a current project admin. The function cannot verify who is
calling: a compromised API process can read admin IDs and mark traces, which
hides them at once and queues their removal, under a false author. The marker's
`actor_id` is therefore not proof of who asked. The runtime grants cover tables across all projects. The application
must authorize the project and scope every query to it.

Compose sets database-level privileges at initialization. Its migration service
applies the schema and table grants after `upgrade head`. The readiness probe
uses the `alembic_version` grant to check the current revision.
